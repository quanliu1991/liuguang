"""部署生命周期操作：停止 / 重启 / 启动。

与 delete_runtime_deployment 的区别：本服务保留 DB 记录与容器（stop 不删除），
只操作远端 docker 容器状态并回写 deployments.status。

状态回写约定：
- stop  -> status="stopped", health_status="unknown"
- start / restart 成功 -> status="starting"（与部署线程占用的 pending 区分；
  watch/扫描确认端口与容器后再回到 running）
"""
import logging
import shlex
import threading

from sqlalchemy.orm import Session

from database.models import Deployment, Server
from services.prometheus_scrape_service import register_model_target
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

# 容器操作的最长等待（stop -t 30 最长 30s 后 SIGKILL，给足余量）
_DOCKER_OP_TIMEOUT = 60


class LifecycleError(Exception):
    """生命周期操作失败（带用户可读信息）。"""


def _container_state(ssh: SSHService, container: str) -> str | None:
    """查询容器 State（返回 running/exited/... ；容器不存在返回 None）。"""
    name = shlex.quote(container)
    code, out, _err = ssh.exec_command(
        f"docker inspect -f '{{{{.State.Status}}}}' {name} 2>/dev/null", timeout=15
    )
    if code != 0:
        return None
    state = (out or "").strip().splitlines()[0] if (out or "").strip() else ""
    return state or None


def _validate(db: Session, deploy_id: int, action: str) -> tuple[Deployment, Server]:
    if action not in ("stop", "start", "restart"):
        raise LifecycleError(f"不支持的操作: {action}")
    deploy = db.query(Deployment).filter(Deployment.id == deploy_id).first()
    if not deploy:
        raise LifecycleError("部署不存在")
    server = db.query(Server).filter(Server.id == deploy.server_id).first()
    if not server:
        raise LifecycleError("部署对应的服务器记录不存在")
    return deploy, server


def _write_back_status(deploy_id: int, running: bool) -> None:
    """独立 session 回写状态（HTTP 请求的 db 可能带旧事务快照）。"""
    from database.models import SessionLocal
    from services import event_bus

    s = SessionLocal()
    try:
        row = s.query(Deployment).filter(Deployment.id == deploy_id).first()
        if row:
            if running:
                # 不直接写 running：模型加载中端口未就绪，watch 会校正。
                # starting 与部署中的 pending 分开，避免重启进程时被当成中断部署清掉。
                row.status = "starting"
                row.health_status = "starting"
            else:
                row.status = "stopped"
                row.health_status = "unknown"
                row.health_reachability = "unknown"
            s.commit()
            event_bus.emit(
                "deployment.status",
                deploy_id,
                {"status": row.status, "reason": "lifecycle"},
            )
    finally:
        s.close()


def control_deployment(db: Session, deploy_id: int, action: str) -> dict:
    """同步执行 stop / start / restart（供测试与需要确定结果的调用方使用）。

    返回 {"status": ..., "container_state": ..., "message": ...}；
    SSH 不可达 / 容器不存在时抛 LifecycleError（HTTP 层转 4xx/5xx）。
    """
    deploy, server = _validate(db, deploy_id, action)
    container = deploy.service_name

    ssh = SSHService(
        host=server.ip,
        username=server.ssh_user,
        key_content=server.ssh_key or None,
        port=server.ssh_port or 22,
    )
    try:
        state = _container_state(ssh, container)
        if state is None:
            raise LifecycleError(
                f"目标服务器上不存在容器 {container}（可能已被删除或改名）"
            )

        if action == "stop":
            if state == "exited":
                new_state = "exited"
            else:
                code, _out, err = ssh.exec_command(
                    f"docker stop -t 30 {shlex.quote(container)}",
                    timeout=_DOCKER_OP_TIMEOUT,
                )
                if code != 0:
                    raise LifecycleError(f"docker stop 失败: {err or f'exit={code}'}")
                new_state = _container_state(ssh, container) or "stopped"
        else:
            # start / restart：exited 容器 restart 等价 start（docker 原生支持）
            if action == "start" and state == "running":
                new_state = "running"  # 幂等：已在运行直接成功
            else:
                cmd = (
                    f"docker start {shlex.quote(container)}"
                    if action == "start"
                    else f"docker restart -t 30 {shlex.quote(container)}"
                )
                code, _out, err = ssh.exec_command(cmd, timeout=_DOCKER_OP_TIMEOUT)
                if code != 0:
                    raise LifecycleError(f"docker {action} 失败: {err or f'exit={code}'}")
                new_state = _container_state(ssh, container) or "running"
    finally:
        ssh.close()

    _write_back_status(deploy_id, running=(new_state == "running"))
    if action in ("start", "restart") and new_state == "running":
        try:
            register_model_target(server.ip, deploy.port, deploy.protocol or "http")
        except Exception as exc:
            logger.warning(
                "登记 Prometheus 探测失败 deploy=%s %s:%s: %s",
                deploy_id, server.ip, getattr(deploy, "port", ""), exc,
            )
    verb = {"stop": "已停止", "start": "已启动", "restart": "已重启"}[action]
    logger.info(
        "生命周期操作 %s #%s (%s@%s): 容器状态=%s",
        action, deploy_id, container, server.ip, new_state,
    )
    return {
        "status": "starting" if new_state == "running" else "stopped",
        "container_state": new_state,
        "message": f"容器 {container} {verb}（当前容器状态: {new_state}）",
    }


def recover_status_after_lifecycle_error(
    db: Session, deploy_id: int, container_state: str | None
) -> None:
    """后台生命周期失败后按容器真实状态回写，避免把仍在跑的服务标成 failed。"""
    row = db.query(Deployment).filter(Deployment.id == deploy_id).first()
    if not row:
        return
    if container_state == "running":
        row.status = "running"
    elif container_state in ("exited", "dead", "created"):
        row.status = "stopped"
        row.health_status = "unknown"
    db.commit()


def control_deployment_async(db: Session, deploy_id: int, action: str) -> dict:
    """异步版：同步完成存在性校验后立刻返回 accepted，SSH 操作放后台线程。

    大模型容器 stop/restart 可能耗时（vLLM 优雅退出数十秒），HTTP 请求不应挂着等。
    前端拿 accepted 后靠列表轮询/watch 校正最终状态。
    """
    deploy, server = _validate(db, deploy_id, action)
    container = deploy.service_name

    def _bg() -> None:
        from database.models import SessionLocal

        s = SessionLocal()
        try:
            control_deployment(s, deploy_id, action)
        except Exception as exc:  # 后台失败：先看容器真实状态再回写
            logger.warning("生命周期操作 %s #%s 后台执行失败: %s", action, deploy_id, exc)
            try:
                row = s.query(Deployment).filter(Deployment.id == deploy_id).first()
                state = None
                if row:
                    srv = s.query(Server).filter(Server.id == row.server_id).first()
                    if srv:
                        ssh = SSHService(
                            host=srv.ip,
                            username=srv.ssh_user,
                            key_content=srv.ssh_key or None,
                            port=srv.ssh_port or 22,
                        )
                        try:
                            state = _container_state(ssh, row.service_name)
                        finally:
                            ssh.close()
                    recover_status_after_lifecycle_error(s, deploy_id, state)
                    if state is None and row.status not in ("running", "stopped", "starting"):
                        row.status = "failed"
                        row.health_status = "unknown"
                        s.commit()
            except Exception:
                s.rollback()
        finally:
            s.close()

    threading.Thread(target=_bg, daemon=True, name=f"lifecycle-{action}-{deploy_id}").start()
    return {
        "status": "accepted",
        "message": f"容器 {container} 的 {action} 指令已提交，状态稍后自动更新",
    }
