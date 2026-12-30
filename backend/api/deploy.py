from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from database.models import Deployment, Model, Server
from services.curl_generate_service import effective_service_type_for_deploy
from services.deployment_runtime_service import (
    is_generic_model_token,
    merge_gpu_spec,
    served_names_from_container,
)
from services.ssh_service import SSHService
from pydantic import BaseModel
from datetime import datetime
import json
import shlex


class DeployCreate(BaseModel):
    service_name: str
    server_id: int
    model_id: int
    image: str
    port: int
    gpus: str
    # v0.0.3 new fields
    template_name: str = ""
    service_type: str = "chat"
    api_key: str = ""
    protocol: str = "http"
    consul_host: str = ""
    consul_port: int = 8500
    allow_consul: bool = False
    extra_env: dict = {}
    # v0.0.6：public=上监控页；internal（默认）=平台内可见
    visibility: str = "internal"


class DeployResponse(BaseModel):
    id: int
    service_name: str
    server_id: int
    model_id: int
    model_name: str = ""
    image: str
    port: int
    gpus: str
    status: str
    yaml_content: str
    from_source: str
    detected_model_name: str = ""
    # v0.0.3 new fields
    template_name: str = ""
    service_type: str = "chat"
    health_status: str = "unknown"
    health_reachability: str = "unknown"
    health_url: str = ""
    api_key: str = ""
    protocol: str = "http"
    probe_endpoint: str = ""
    created_at: datetime

    class Config:
        from_attributes = True


# 列表接口输出白名单：不含 api_key / yaml_content / extra_env / consul_* 等敏感或大字段。
# 前端 curl 功能经 /api/deployments/{id}/curl 单点获取，不依赖列表里的 api_key。
_LIST_FIELDS = (
    "id", "service_name", "server_id", "model_id", "model_name",
    "image", "port", "gpus", "status", "from_source",
    "detected_model_name", "template_name", "service_type",
    "health_status", "health_reachability", "health_url",
    "protocol", "probe_endpoint", "created_at", "visibility",
)


def _snapshot_dict(yaml_content: str | None) -> dict:
    if not yaml_content:
        return {}
    try:
        parsed = json.loads(yaml_content)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _coherent_health(status: str | None, health: str | None, reach: str | None, port) -> tuple[str, str]:
    """健康列只展示能和容器状态对上的结论。

    停掉、没有端口，不能继续显示上一次的健康结果。
    容器仍在跑、但探测没有拿到 HTTP 状态（超时，或连不上且可达性未知），
    也不能标成超时/异常：那只说明这次探测没讲通，不说明服务挂了。
    有明确 HTTP 响应的异常（reachability=external）以及认证失败仍保留。
    """
    if (status or "") in ("stopped", "failed") or not port:
        return "unknown", "unknown"
    health_s = health or "unknown"
    reach_s = reach or "unknown"
    if (status or "") == "running" and health_s == "timeout":
        return "unknown", "unknown"
    if (status or "") == "running" and health_s == "unhealthy" and reach_s in ("unknown", ""):
        return "unknown", "unknown"
    return health_s, reach_s


def get_deployments(db: Session, status: str | None = None, server_id: int | None = None, search: str | None = None):
    """列表查询。可选服务端过滤：status（容器状态）、server_id、search（模糊匹配服务名/模型名）。

    三个参数都缺省时行为与历史版本一致（全量），StatusPage / agent 等现有调用方零影响。
    """
    query = (
        db.query(Deployment, Model.name.label("model_name"))
        .outerjoin(Model, Deployment.model_id == Model.id)
    )
    if status:
        query = query.filter(Deployment.status == status)
    if server_id is not None:
        query = query.filter(Deployment.server_id == server_id)
    if search:
        like = f"%{search.strip()}%"
        query = query.filter(
            Deployment.service_name.ilike(like)
            | Deployment.model_name.ilike(like)
            | Deployment.detected_model_name.ilike(like)
            | Model.name.ilike(like)
        )
    rows = query.all()
    results = []
    for deploy, model_name in rows:
        d = {name: getattr(deploy, name, None) for name in _LIST_FIELDS}
        catalog = model_name or deploy.model_name or ""
        if is_generic_model_token(catalog):
            catalog = ""
        snapshot = _snapshot_dict(deploy.yaml_content)
        aliases = served_names_from_container(snapshot)
        if not aliases:
            detected = (deploy.detected_model_name or "").strip()
            if detected and not is_generic_model_token(detected):
                aliases = detected.split()
        d["model_name"] = catalog
        d["served_model_name"] = aliases[0] if aliases else ""
        d["served_model_aliases"] = aliases
        merged_gpus = merge_gpu_spec(snapshot)
        if merged_gpus:
            d["gpus"] = merged_gpus
        health, reach = _coherent_health(
            d.get("status"), d.get("health_status"), d.get("health_reachability"), d.get("port"),
        )
        d["health_status"] = health
        d["health_reachability"] = reach
        d["service_type"] = effective_service_type_for_deploy(
            d.get("service_type"),
            d.get("image"),
            d.get("service_name"),
            d.get("template_name"),
        )
        results.append(d)
    return results


def get_deployment(db: Session, deploy_id: int):
    return db.query(Deployment).filter(Deployment.id == deploy_id).first()


def _remove_stale_container(db: Session, deploy: Deployment) -> None:
    """同名重部署前先拆掉旧容器，避免库记录删了容器还占卡占端口。"""
    server = db.query(Server).filter(Server.id == deploy.server_id).first()
    if not server:
        return
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key or None,
            port=server.ssh_port or 22,
        )
        code, _out, err = ssh.exec_command(
            f"docker rm -f {shlex.quote(deploy.service_name)}", timeout=60
        )
        err_text = err or ""
        if code != 0 and "No such container" not in err_text and "No such object" not in err_text:
            raise ValueError(f"无法清理旧容器 {deploy.service_name}: {err_text or code}")
    finally:
        if ssh:
            ssh.close()


def create_deployment(db: Session, data: DeployCreate):
    existing = db.query(Deployment).filter(
        Deployment.service_name == data.service_name,
        Deployment.server_id == data.server_id,
    ).first()
    if existing:
        if existing.status in ("running", "pending", "starting"):
            raise ValueError(
                f"服务器 {data.server_id} 上的服务名 '{data.service_name}' "
                f"当前状态为 {existing.status}，请等待结束或使用其他名称"
            )
        _remove_stale_container(db, existing)
        db.delete(existing)
        db.commit()

    payload = data.model_dump()
    payload["extra_env"] = json.dumps(payload.get("extra_env") or {}, ensure_ascii=False)

    deployment = Deployment(**payload, status="pending")
    db.add(deployment)
    try:
        db.commit()
    except IntegrityError as exc:
        # 并发下两个请求同时通过 existing-is-None 检查，靠唯一索引兜底
        db.rollback()
        raise ValueError(
            f"服务器 {data.server_id} 上的服务名 '{data.service_name}' 已存在（并发冲突）"
        ) from exc
    db.refresh(deployment)
    return deployment


def update_deployment_status(db: Session, deploy_id: int, status: str, yaml_content: str = None):
    deployment = db.query(Deployment).filter(Deployment.id == deploy_id).first()
    if not deployment:
        return None
    deployment.status = status
    if yaml_content:
        deployment.yaml_content = yaml_content
    db.commit()
    db.refresh(deployment)
    return deployment


def delete_deployment(db: Session, deploy_id: int):
    deployment = db.query(Deployment).filter(Deployment.id == deploy_id).first()
    if not deployment:
        return False
    db.delete(deployment)
    db.commit()
    # 清理内存探测缓存：已删部署的健康结果继续留在 service_probe_service
    # 的 _probe_results 里既是内存泄漏，也会让 /api/deployments/health-all
    # 返回已不存在部署的旧状态
    from services.service_probe_service import remove_probe_result

    remove_probe_result(deploy_id)
    return True
