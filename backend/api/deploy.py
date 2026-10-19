from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from database.models import Deployment, Model
from services.curl_generate_service import effective_service_type_for_deploy
from pydantic import BaseModel
from datetime import datetime
import json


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


def get_deployments(db: Session):
    rows = (
        db.query(Deployment, Model.name.label("model_name"))
        .outerjoin(Model, Deployment.model_id == Model.id)
        .all()
    )
    results = []
    for deploy, model_name in rows:
        d = {name: getattr(deploy, name, None) for name in _LIST_FIELDS}
        d["model_name"] = model_name or deploy.model_name or ""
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


def create_deployment(db: Session, data: DeployCreate):
    existing = db.query(Deployment).filter(
        Deployment.service_name == data.service_name,
        Deployment.server_id == data.server_id,
    ).first()
    if existing:
        if existing.status == "running":
            raise ValueError(f"服务器 {data.server_id} 上的服务名 '{data.service_name}' 已在运行中，请使用其他名称")
        else:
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
    return True
