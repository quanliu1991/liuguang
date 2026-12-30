from __future__ import annotations

import hashlib
import json
import logging
import shlex
from datetime import datetime
from typing import Any, Callable

from sqlalchemy.orm import Session

from api.agent import get_action, mark_action_status, write_audit
from api.deploy import DeployCreate, create_deployment, delete_deployment, get_deployment
from api.image import ImageVersionCreate, ImageVersionUpdate, create_image_version, delete_image_version, update_image_version
from api.model import ModelCreate, ModelUpdate, create_model, delete_model, update_model
from api.server import ServerCreate, ServerUpdate, create_server, delete_server, get_server, update_server
from database.models import AgentAction
from services.agent.constants import UNDEPLOY_RISK_WARNING
from services.agent.redaction import redact_value
from services.deploy_service import (
    get_deploy_progress,
    run_deployment_async,
    unwatch_deploy_progress,
    watch_deploy_progress,
)
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

DeployFn = Callable[[Session, dict[str, Any]], dict[str, Any]]
UndeployFn = Callable[[Session, dict[str, Any]], dict[str, Any]]

UNDEPLOY_RESULT_MESSAGE = "删除请求已执行，不代表实例已确认释放资源。"
_PROGRESS_ACTION_TYPES = {"deploy", "clone_deployment", "deploy_from_snapshot"}


class ActionExecutorError(ValueError):
    pass


def bind_agent_deploy_progress(conversation_id: int, deploy_id: int, session_factory=None) -> None:
    """把部署线程的进度写回智能体会话。

    部署类动作在请求测试通过前保持 running。进度变成 done 才标 succeeded，
    failed 时把日志和修改建议写进动作错误。
    """
    from database.models import AgentAction, SessionLocal

    factory = session_factory or SessionLocal

    def _finish_action(db, progress: dict) -> None:
        status = progress.get("status")
        if status not in ("done", "failed"):
            return
        action = (
            db.query(AgentAction)
            .filter(AgentAction.deployment_id == deploy_id, AgentAction.status == "running")
            .order_by(AgentAction.id.desc())
            .first()
        )
        if not action:
            return
        from api.agent import append_event, mark_action_status, to_action_response

        if status == "done":
            action = mark_action_status(
                db,
                action.id,
                "succeeded",
                result={"deployment_id": deploy_id, "message": progress.get("message") or "请求测试通过"},
            )
        else:
            action = mark_action_status(db, action.id, "failed", error=str(progress.get("message") or "部署失败"))
        append_event(db, conversation_id, "action.status", to_action_response(action))

    def _on_progress(progress: dict) -> None:
        db = factory()
        try:
            from api.agent import append_event

            append_event(
                db,
                conversation_id,
                "deployment.progress",
                {"deployment_id": deploy_id, **progress},
            )
            _finish_action(db, progress)
        except Exception:
            logger.exception("写入部署进度事件失败 deploy=%s", deploy_id)
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()

    current = get_deploy_progress(deploy_id)
    if current and current.get("status") in ("done", "failed"):
        _on_progress(current)
        return
    watch_deploy_progress(deploy_id, _on_progress)
    current = get_deploy_progress(deploy_id)
    if not current:
        return
    _on_progress(current)
    if current.get("status") in ("done", "failed"):
        unwatch_deploy_progress(deploy_id, _on_progress)


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def default_deploy(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    # gpus 为空（标准方案自动挑卡模式）：按 _auto_gpu_count 在目标机挑 N 张空闲
    gpus = str(params.get("gpus") or "")
    if not gpus.strip():
        auto_count = int(params.get("_auto_gpu_count") or 1)
        if auto_count > 0:
            from services.deployment_clone_service import pick_free_gpus
            from api.server import get_server as _get_server

            server = _get_server(db, int(params["server_id"]))
            if not server:
                raise ActionExecutorError("server not found")
            picked = pick_free_gpus(server, auto_count)
            gpus = ",".join(str(g) for g in picked)
        else:
            raise ActionExecutorError("deploy params missing gpus")
    data = DeployCreate(
        service_name=params["service_name"],
        server_id=int(params["server_id"]),
        model_id=int(params["model_id"]),
        image=params["image"],
        port=int(params["port"]),
        gpus=gpus,
        template_name=params.get("template_name") or "",
        service_type=params.get("service_type") or "chat",
        api_key=params.get("api_key") or "",
        protocol=params.get("protocol") or "http",
        consul_host=params.get("consul_host") or "",
        consul_port=int(params.get("consul_port") or 8500),
        allow_consul=bool(params.get("allow_consul") or False),
        extra_env=params.get("extra_env") or {},
        visibility="public" if params.get("visibility") == "public" else "internal",
    )
    deployment = create_deployment(db, data)
    run_deployment_async(
        deploy_id=deployment.id,
        server_id=data.server_id,
        model_id=data.model_id,
        image=data.image,
        port=data.port,
        gpus=data.gpus,
        consul_host=data.consul_host,
        consul_token="",
        service_name=data.service_name,
        template_name=data.template_name,
        service_type=data.service_type,
        api_key=data.api_key,
        protocol=data.protocol,
        consul_port=data.consul_port,
        allow_consul=data.allow_consul,
        extra_env=data.extra_env,
    )
    return {"id": deployment.id, "status": "pending", "await_ready": True}


def delete_runtime_deployment(db: Session, deploy_id: int) -> dict[str, Any]:
    deploy = get_deployment(db, deploy_id)
    if not deploy:
        raise ActionExecutorError("deployment not found")

    remote_deleted = False
    remote_error = None
    server = get_server(db, deploy.server_id)
    if server:
        try:
            ssh = SSHService(
                host=server.ip,
                username=server.ssh_user,
                key_content=server.ssh_key,
                port=getattr(server, "ssh_port", None) or 22,
            )
            exit_code, _output, error = ssh.exec_command(f"docker rm -f {shlex.quote(deploy.service_name)}")
            ssh.close()
            remote_deleted = exit_code == 0
            if not remote_deleted:
                remote_error = error or f"exit_code={exit_code}"
                err_text = remote_error or ""
                if "No such container" in err_text or "No such object" in err_text:
                    remote_deleted = True
                    remote_error = None
            logger.info(
                "容器删除: %s on %s, exit_code=%s",
                deploy.service_name,
                server.ip,
                exit_code,
            )
        except Exception as exc:
            remote_error = str(exc)
            logger.warning("删除容器失败 %s: %s", deploy_id, exc)

    if server and not remote_deleted:
        raise ActionExecutorError(f"删除容器失败: {remote_error or 'unknown'}")

    # 部署删除前自动落库为方案（持久保存部署方式，便于后续快速复刻）
    # 失败不阻断删除（用户删除意图优先）；可通过 LIUGUANG_SNAPSHOT_ON_DELETE=0 关闭
    import os as _os
    if _os.environ.get("LIUGUANG_SNAPSHOT_ON_DELETE", "1") != "0":
        try:
            from services.deployment_snapshot_service import save_snapshot
            snap = save_snapshot(db, deploy)
            logger.info(
                "部署删除前已自动落库为方案 #%s: %s", snap.id, snap.name,
            )
        except Exception as exc:
            logger.warning("部署删除前保存方案失败（不阻断删除）: %s", exc)
            db.rollback()

    if not delete_deployment(db, deploy_id):
        raise ActionExecutorError("deployment not found")

    return {
        "status": "deleted",
        "warnings": [UNDEPLOY_RISK_WARNING],
        "message": UNDEPLOY_RESULT_MESSAGE,
        "remote_deleted": remote_deleted,
        "remote_error": remote_error,
        "executed_at": datetime.utcnow().isoformat(),
    }


def default_undeploy(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    return delete_runtime_deployment(db, int(params["deployment_id"]))


def execute_clone_deployment(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    """克隆部署：params 已由 prepare_clone_deployment 组装好，直接走部署流程。"""
    from api.deploy import DeployCreate, create_deployment
    from services.deploy_service import run_deployment_async

    create_req = DeployCreate(
        service_name=params["service_name"],
        server_id=int(params["target_server_id"]),
        model_id=int(params["model_id"]),
        image=params["image"],
        port=int(params["port"]),
        gpus=params["gpus"],
        template_name=params.get("template_name") or "",
        service_type=params.get("service_type") or "chat",
        # 可见性随源部署携带；未标记者保持 internal 默认
        visibility="public" if params.get("visibility") == "public" else "internal",
        api_key=params.get("api_key") or "",
        protocol=params.get("protocol") or "http",
        extra_env={
            **(params.get("extra_env") or {}),
            # 透传源部署的真实 vLLM 启动参数（vllm serve 风格镜像必须用，否则 unrecognized arguments）
            "vllm_command": params.get("vllm_command") or [],
            "is_vllm_serve_style": bool(params.get("is_vllm_serve_style")),
            "source_model_path": params.get("_source_model_path") or "",
            "extra_volumes": params.get("extra_volumes") or [],
        },
    )
    try:
        deployment = create_deployment(db, create_req)
    except ValueError as exc:
        raise ActionExecutorError(str(exc)) from exc

    run_deployment_async(
        deploy_id=deployment.id,
        server_id=create_req.server_id,
        model_id=create_req.model_id,
        image=create_req.image,
        port=create_req.port,
        gpus=create_req.gpus,
        consul_host="consul.internal",
        consul_token="auto-generated-token",
        service_name=create_req.service_name,
        template_name=create_req.template_name,
        service_type=create_req.service_type,
        api_key=create_req.api_key,
        protocol=create_req.protocol,
        consul_port=8500,
        allow_consul=False,
        extra_env=create_req.extra_env,
    )
    return {
        "status": "cloning",
        "deployment_id": deployment.id,
        "service_name": deployment.service_name,
        "target_server_id": create_req.server_id,
        "port": create_req.port,
        "gpus": create_req.gpus,
        "note": "克隆部署已启动，进度可通过部署详情 / 部署列表查看",
        "await_ready": True,
    }


# ====== 部署方案库 ======

def execute_save_snapshot(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    """把部署保存为方案（params 由 prepare_save_snapshot 组装）。"""
    from services.deployment_snapshot_service import save_snapshot, snapshot_to_dict
    deploy = get_deployment(db, int(params["deployment_id"]))
    if not deploy:
        raise ActionExecutorError(f"deployment {params['deployment_id']} not found")
    snap = save_snapshot(
        db,
        deploy,
        name=params.get("name") or "",
        description=params.get("description") or "",
    )
    return {
        "status": "saved",
        "snapshot_id": snap.id,
        "name": snap.name,
        **{k: v for k, v in snapshot_to_dict(snap, db).items() if k in ("image", "gpu_count", "port", "template_name")},
    }


def execute_delete_snapshot(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    from services.deployment_snapshot_service import delete_snapshot
    ok = delete_snapshot(db, int(params["snapshot_id"]))
    if not ok:
        raise ActionExecutorError(f"snapshot {params['snapshot_id']} not found")
    return {
        "status": "deleted",
        "snapshot_id": int(params["snapshot_id"]),
        "name": params.get("name", ""),
    }


def execute_deploy_from_snapshot(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    """从方案实例化部署（params 由 prepare_deploy_from_snapshot 组装）。"""
    from api.deploy import DeployCreate, create_deployment
    from services.deploy_service import run_deployment_async

    create_req = DeployCreate(
        service_name=params["service_name"],
        server_id=int(params["target_server_id"]),
        model_id=int(params["model_id"]),
        image=params["image"],
        port=int(params["port"]),
        gpus=params["gpus"],
        template_name=params.get("template_name") or "",
        service_type=params.get("service_type") or "chat",
        # 可见性随方案携带；未标记者保持 internal 默认
        visibility="public" if params.get("visibility") == "public" else "internal",
        api_key=params.get("api_key") or "",
        protocol=params.get("protocol") or "http",
        extra_env={
            **(params.get("extra_env") or {}),
            # 透传方案保存的真实 vLLM 启动参数
            "vllm_command": params.get("vllm_command") or [],
            "is_vllm_serve_style": bool(params.get("is_vllm_serve_style")),
            "source_model_path": params.get("_source_model_path") or "",
            "extra_volumes": params.get("extra_volumes") or [],
        },
    )
    try:
        deployment = create_deployment(db, create_req)
    except ValueError as exc:
        raise ActionExecutorError(str(exc)) from exc

    run_deployment_async(
        deploy_id=deployment.id,
        server_id=create_req.server_id,
        model_id=create_req.model_id,
        image=create_req.image,
        port=create_req.port,
        gpus=create_req.gpus,
        consul_host="consul.internal",
        consul_token="auto-generated-token",
        service_name=create_req.service_name,
        template_name=create_req.template_name,
        service_type=create_req.service_type,
        api_key=create_req.api_key,
        protocol=create_req.protocol,
        consul_port=8500,
        allow_consul=False,
        extra_env=create_req.extra_env,
    )
    return {
        "status": "deploying",
        "deployment_id": deployment.id,
        "snapshot_id": int(params.get("snapshot_id") or 0),
        "snapshot_name": params.get("snapshot_name", ""),
        "service_name": deployment.service_name,
        "target_server_id": create_req.server_id,
        "port": create_req.port,
        "gpus": create_req.gpus,
        "note": "从方案实例化的部署已启动，进度可通过部署列表查看",
        "await_ready": True,
    }


def _probe_server_ssh(server) -> tuple[bool, str]:
    """新服务器连通性预检：能否用库内凭据或控制机默认 key 建立 SSH。

    返回 (ok, message)。ok=False 时 message 是给用户的修复指引。
    """
    from services.ssh_service import SSHService

    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key or None,
            port=getattr(server, "ssh_port", None) or 22,
        )
        ssh.close()
        return True, "SSH 免密连通正常"
    except Exception as exc:
        reason = str(exc) or exc.__class__.__name__
        if "Authentication" in reason or "auth" in reason.lower():
            guide = (
                f"SSH 认证失败：服务器 {server.ip} 不接受控制机的密钥。"
                f"请到「服务器 → 配置」（或 POST /api/servers/{server.id}/auto-setup）"
                "输入该机 root 密码完成自动配置（布公钥+存私钥），或在目标机执行："
                "ssh-copy-id <控制机用户>@<控制机IP>。配置完成后即可自动采集 GPU/容器信息。"
            )
        elif "timed out" in reason.lower() or "timeout" in reason.lower():
            guide = (
                f"SSH 连接超时：检查 {server.ip} 的网络可达性、防火墙与 sshd 端口"
                f"（当前配置端口 {getattr(server, 'ssh_port', None) or 22}）。"
            )
        else:
            guide = f"SSH 连接失败：{reason}"
        return False, guide


def execute_create_server(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    server = create_server(
        db,
        ServerCreate(
            name=params["name"],
            ip=params["ip"],
            ssh_user=params["ssh_user"],
            ssh_port=int(params.get("ssh_port") or 22),
            gpu_count=int(params.get("gpu_count") or 0),
        ),
    )
    ssh_ok, ssh_guide = _probe_server_ssh(server)
    result: dict[str, Any] = {
        "id": server.id,
        "name": server.name,
        "ip": server.ip,
        "status": "created",
        "ssh_ok": ssh_ok,
    }
    if not ssh_ok:
        result["status"] = "created_ssh_pending"
        result["note"] = (
            "服务器记录已创建，但 SSH 还连不通（GPU/容器信息无法自动采集）："
            + ssh_guide
        )
    return result


def execute_update_server(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    server_id = int(params["server_id"])
    updates = {
        key: params[key]
        for key in ("name", "ip", "ssh_user", "ssh_port", "gpu_count")
        if key in params
    }
    server = update_server(db, server_id, ServerUpdate(**updates))
    if not server:
        raise ActionExecutorError("server not found")
    return {"id": server.id, "name": server.name, "ip": server.ip, "status": "updated"}


def execute_delete_server(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    server_id = int(params["server_id"])
    if not delete_server(db, server_id):
        raise ActionExecutorError("server not found")
    return {"id": server_id, "status": "deleted"}


def execute_create_model(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    model = create_model(
        db,
        ModelCreate(
            name=params["name"],
            path=params.get("path"),
            gpu_required=int(params.get("gpu_required") or 1),
            size=params.get("size"),
            key_path=params.get("key_path"),
            weight_bytes=params.get("weight_bytes"),
            vram_overhead_gb=params.get("vram_overhead_gb"),
            vram_override_gb=params.get("vram_override_gb"),
        ),
    )
    # 把发现阶段记录的位置登记为 ModelLocation；首个路径同时填到 Model.path，
    # 让"模型路径"在 UI/部署流程里立刻可见，不再是空。
    locations = params.get("discovered_locations") or []
    from services.model_location_service import upsert_location

    for idx, loc in enumerate(locations):
        try:
            upsert_location(
                db,
                model_id=model.id,
                server_id=int(loc["server_id"]),
                path=str(loc["path"]),
                source="discovered",
                size_bytes=loc.get("size_bytes"),
                verified=True,
            )
            if idx == 0 and not model.path:
                model.path = str(loc["path"])
                db.commit()
                db.refresh(model)
        except Exception as exc:
            # upsert 失败后 session 可能处于 failed 事务状态，rollback 防止
            # 后续 mark_action_status 的 commit 抛 PendingRollbackError
            try:
                db.rollback()
            except Exception:
                pass
            logger.warning("登记 ModelLocation 失败 model=%s loc=%s: %s", model.id, loc, exc)
    return {
        "id": model.id,
        "name": model.name,
        "status": "created",
        "path": model.path,
        "locations_registered": len(locations),
    }


def execute_update_model(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    model_id = int(params["model_id"])
    updates = {
        key: params[key]
        for key in (
            "name",
            "path",
            "gpu_required",
            "size",
            "key_path",
            "weight_bytes",
            "vram_overhead_gb",
            "vram_override_gb",
        )
        if key in params
    }
    model = update_model(db, model_id, ModelUpdate(**updates))
    if not model:
        raise ActionExecutorError("model not found")
    return {"id": model.id, "name": model.name, "status": "updated"}


def execute_delete_model(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    model_id = int(params["model_id"])
    if not delete_model(db, model_id):
        raise ActionExecutorError("model not found")
    return {"id": model_id, "status": "deleted"}


def execute_create_image(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    image = create_image_version(
        db,
        ImageVersionCreate(
            name=params["name"],
            version=params["version"],
            image_url=params["image_url"],
            is_latest=bool(params.get("is_latest") or False),
        ),
    )
    return {
        "id": image.id,
        "name": image.name,
        "version": image.version,
        "status": "created",
    }


def execute_update_image(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    image_id = int(params["image_id"])
    updates = {
        key: params[key]
        for key in ("name", "version", "image_url", "is_latest")
        if key in params
    }
    image = update_image_version(db, image_id, ImageVersionUpdate(**updates))
    if not image:
        raise ActionExecutorError("image not found")
    return {
        "id": image.id,
        "name": image.name,
        "version": image.version,
        "status": "updated",
    }


def execute_delete_image(db: Session, params: dict[str, Any]) -> dict[str, Any]:
    image_id = int(params["image_id"])
    if not delete_image_version(db, image_id):
        raise ActionExecutorError("image not found")
    return {"id": image_id, "status": "deleted"}


_ACTION_EXECUTORS: dict[str, Callable[[Session, dict[str, Any]], dict[str, Any]]] = {
    "deploy": default_deploy,
    "undeploy": default_undeploy,
    "clone_deployment": execute_clone_deployment,
    "save_snapshot": execute_save_snapshot,
    "delete_snapshot": execute_delete_snapshot,
    "deploy_from_snapshot": execute_deploy_from_snapshot,
    "create_server": execute_create_server,
    "update_server": execute_update_server,
    "delete_server": execute_delete_server,
    "create_model": execute_create_model,
    "update_model": execute_update_model,
    "delete_model": execute_delete_model,
    "create_image": execute_create_image,
    "update_image": execute_update_image,
    "delete_image": execute_delete_image,
}


def _settle_deploy_action(db: Session, action: AgentAction, result: dict[str, Any]) -> AgentAction:
    """部署要等请求测试通过才算成功。其他动作确认执行完就结束。"""
    db.refresh(action)
    deploy_id = result.get("id") or result.get("deployment_id")
    if result.get("await_ready") and deploy_id:
        action.deployment_id = int(deploy_id)
        action.result_json = json.dumps(redact_value(result), ensure_ascii=False, default=str)
        action.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(action)
        bind_agent_deploy_progress(action.conversation_id, int(deploy_id))
        return action
    return mark_action_status(
        db,
        action.id,
        "succeeded",
        result=redact_value(result),
        deployment_id=int(deploy_id) if deploy_id else None,
    )


class ActionExecutor:
    def __init__(
        self,
        deploy_fn: DeployFn | None = None,
        undeploy_fn: UndeployFn | None = None,
    ) -> None:
        self.deploy_fn = deploy_fn or default_deploy
        self.undeploy_fn = undeploy_fn or default_undeploy
        self._locks: set[int] = set()

    def execute(self, db: Session, action_id: int) -> Any:
        action = get_action(db, action_id)
        if not action:
            raise ActionExecutorError("action not found")
        if action.status == "succeeded":
            return action
        if action.status != "confirmed":
            raise ActionExecutorError("action is not confirmed")
        if _hash_text(action.params_json) != action.params_hash:
            raise ActionExecutorError("action params hash mismatch")
        if action.id in self._locks:
            return action
        # 原子抢锁：条件 UPDATE（WHERE status='confirmed'）检查 rowcount，
        # 多 worker / 多线程并发确认时只有一个能进入执行，其余直接返回。
        # 进程内 _locks 只作同进程快速去重，不再承担跨请求互斥。
        claimed = (
            db.query(AgentAction)
            .filter(AgentAction.id == action.id, AgentAction.status == "confirmed")
            .update(
                {AgentAction.status: "running", AgentAction.updated_at: datetime.utcnow()},
                synchronize_session=False,
            )
        )
        db.commit()
        if not claimed:
            # 已被并发请求抢走（或状态已迁移），幂等返回当前记录
            return get_action(db, action_id) or action
        self._locks.add(action.id)
        try:
            params = json.loads(action.params_json)
            if action.action_type == "deploy":
                result = self.deploy_fn(db, params)
                action = _settle_deploy_action(db, action, result)
            elif action.action_type == "undeploy":
                result = self.undeploy_fn(db, params)
                if "warnings" not in result:
                    result["warnings"] = [UNDEPLOY_RISK_WARNING]
                result.setdefault("message", UNDEPLOY_RESULT_MESSAGE)
                action = mark_action_status(db, action.id, "succeeded", result=result)
            elif action.action_type in _ACTION_EXECUTORS:
                result = _ACTION_EXECUTORS[action.action_type](db, params)
                action = _settle_deploy_action(db, action, result)
            else:
                raise ActionExecutorError(f"unsupported action type {action.action_type}")
            if not result.get("await_ready"):
                write_audit(
                    db,
                    event="action.executed",
                    conversation_id=action.conversation_id,
                    action_id=action.id,
                    actor="system",
                    summary={"action_type": action.action_type, "result": result},
                    status="succeeded",
                )
            if (
                not result.get("await_ready")
                and action.action_type in _PROGRESS_ACTION_TYPES
                and action.deployment_id
            ):
                bind_agent_deploy_progress(action.conversation_id, action.deployment_id)
            return action
        except Exception as exc:
            # session 可能已处于 failed 事务状态（flush 期 IntegrityError 等），
            # 不 rollback 的话下面 mark_action_status 的 commit 会抛 PendingRollbackError，
            # 导致 action 永久卡 running
            try:
                db.rollback()
            except Exception:
                pass
            try:
                mark_action_status(db, action_id, "failed", error=str(exc))
                write_audit(
                    db,
                    event="action.failed",
                    conversation_id=action.conversation_id,
                    action_id=action_id,
                    actor="system",
                    summary={"error": str(exc)},
                    status="failed",
                )
            except Exception as mark_exc:
                logger.error("标记 action %s 失败状态时出错: %s", action_id, mark_exc)
            if isinstance(exc, ActionExecutorError):
                raise
            raise ActionExecutorError(str(exc)) from exc
        finally:
            self._locks.discard(action.id)
