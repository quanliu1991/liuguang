"""外部资源拉取任务：模型下载（ModelScope）与镜像预拉取。

在目标服务器上 nohup 启动下载进程，控制机后台线程轮询：
- 解析日志百分比（modelscope / git clone / docker pull 各自格式）
- du -sb 实测目标目录大小兜底
- 完成后登记 ModelLocation / ImageLocation

风格对齐 deploy_service 的进度模式（进程内 dict + 后台线程）。
"""
import logging
import re
import shlex
import threading
import time
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from database.models import DownloadTask, Server
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

# 与 deploy_service.REMOTE_MODEL_DIR 保持一致；模型默认落在搜索目录下
DEFAULT_MODEL_DEST_PARENT = "/opt/models"
REMOTE_DL_LOG_DIR = "/tmp"

# 轮询间隔（秒）：后台线程对 running 任务的检查频率
POLL_INTERVAL_SECONDS = 10
# 日志尾巴保留长度（字符）
LOG_TAIL_CHARS = 2000
# 进程消失后仍认为"可能还在收尾"的宽限次数（防 nohup 启动间隙误判失败）
PID_GRACE_POLLS = 3

_ACTIVE_TASK_LOCK = threading.Lock()
# {task_id: threading.Thread}
_poll_threads: dict[int, threading.Thread] = {}


def _ssh_for(server: Server) -> SSHService:
    return SSHService(
        host=server.ip,
        username=server.ssh_user,
        key_content=getattr(server, "ssh_key", None) or None,
        port=getattr(server, "ssh_port", None) or 22,
    )


def task_to_dict(task: DownloadTask, server: Server | None = None) -> dict:
    payload = {
        "id": task.id,
        "kind": task.kind,
        "server_id": task.server_id,
        "source_ref": task.source_ref,
        "dest_path": task.dest_path,
        "status": task.status,
        "progress": task.progress,
        "log_tail": task.log_tail,
        "error": task.error,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }
    if server is not None:
        payload["server_name"] = server.name
        payload["server_ip"] = server.ip
    return payload


def _repo_display_name(repo_id: str) -> str:
    """Qwen/Qwen3-32B → Qwen3-32B；无斜线的原样返回。作为模型名与目录名。"""
    name = (repo_id or "").strip().rstrip("/")
    return name.rsplit("/", 1)[-1] if "/" in name else name


def _modelscope_url(repo_id: str) -> str:
    return f"https://www.modelscope.cn/{(repo_id or '').strip().strip('/')}.git"


def _build_model_download_command(repo_id: str, dest: str, log_path: str) -> str:
    """优先 modelscope CLI，无则 git clone 兜底；都写到远端日志。"""
    quoted_repo = shlex.quote(repo_id)
    quoted_dest = shlex.quote(dest)
    quoted_log = shlex.quote(log_path)
    cmd = (
        f"if command -v modelscope >/dev/null 2>&1; then "
        f"modelscope download --model {quoted_repo} --local_dir {quoted_dest}; "
        f"elif command -v git >/dev/null 2>&1; then "
        f"git clone --depth 1 {_modelscope_url(repo_id)} {quoted_dest}; "
        f"else echo 'neither modelscope nor git available' >&2; exit 127; fi "
        f"> {quoted_log} 2>&1"
    )
    return cmd


def _apply_image_mirror(image_ref: str) -> str:
    """给 docker.io 系镜像加 mirror 前缀（可配）；已带 registry 前缀的原样返回。"""
    import os

    mirror = (os.environ.get("LIUGUANG_VLLM_IMAGE_MIRROR") or "").strip().rstrip("/")
    ref = (image_ref or "").strip()
    if not mirror or not ref:
        return ref
    # 已有显式 registry（含 . 或 : 或 localhost）时不改写
    first_seg = ref.split("/", 1)[0]
    if "/" in ref and ("." in first_seg or ":" in first_seg or first_seg == "localhost"):
        return ref
    return f"{mirror}/{ref}"


def _get_active_task(db: Session, server_id: int, source_ref: str) -> Optional[DownloadTask]:
    return (
        db.query(DownloadTask)
        .filter(
            DownloadTask.server_id == int(server_id),
            DownloadTask.source_ref == source_ref,
            DownloadTask.status.in_(("pending", "running")),
        )
        .first()
    )


def create_model_download(
    db: Session,
    server_id: int,
    repo_id: str,
    dest_parent: str = "",
) -> dict:
    """在目标服务器上启动模型下载（modelscope CLI / git 兜底），返回任务。"""
    repo = (repo_id or "").strip()
    if not repo:
        raise ValueError("repo_id 不能为空")
    if "/" not in repo:
        raise ValueError("repo_id 需为完整仓库 id，如 Qwen/Qwen3-32B")
    server = db.query(Server).filter(Server.id == int(server_id)).first()
    if not server:
        raise ValueError("server_not_found")

    existing = _get_active_task(db, server.id, repo)
    if existing:
        return {"task": existing, "duplicated": True}

    model_name = _repo_display_name(repo)
    parent = (dest_parent or "").strip() or DEFAULT_MODEL_DEST_PARENT
    dest = f"{parent.rstrip('/')}/{model_name}"
    task = DownloadTask(
        kind="model",
        server_id=server.id,
        source_ref=repo,
        dest_path=dest,
        status="pending",
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    log_path = f"{REMOTE_DL_LOG_DIR}/liuguang-dl-{task.id}.log"
    inner = _build_model_download_command(repo, dest, log_path)
    launcher = f"mkdir -p {shlex.quote(parent)} && nohup bash -c {shlex.quote(inner)} & echo $!"

    try:
        ssh = _ssh_for(server)
    except Exception as exc:
        task.status = "failed"
        task.error = f"SSH 连接失败: {exc}"
        db.commit()
        raise ValueError(f"SSH 连接失败: {exc}") from exc

    try:
        code, out, err = ssh.exec_command(launcher, timeout=30)
        if code != 0 or not (out or "").strip():
            raise RuntimeError((err or out or "nohup 启动失败").strip()[:300])
        pid = int((out or "").strip().splitlines()[-1])
        task.pid = pid
        task.status = "running"
        db.commit()
    except Exception as exc:
        task.status = "failed"
        task.error = str(exc)[:500]
        db.commit()
        raise ValueError(f"启动下载失败: {exc}") from exc
    finally:
        ssh.close()

    _spawn_poll_thread(db, task.id, server.id)
    return {"task": task, "duplicated": False}


def create_image_pull(db: Session, server_id: int, image_ref: str) -> dict:
    """在目标服务器上预拉取镜像（自动加 mirror 前缀），返回任务。"""
    ref = (image_ref or "").strip()
    if not ref:
        raise ValueError("image_ref 不能为空")
    server = db.query(Server).filter(Server.id == int(server_id)).first()
    if not server:
        raise ValueError("server_not_found")

    effective_ref = _apply_image_mirror(ref)
    existing = _get_active_task(db, server.id, effective_ref) or _get_active_task(db, server.id, ref)
    if existing:
        return {"task": existing, "duplicated": True}

    task = DownloadTask(
        kind="image",
        server_id=server.id,
        source_ref=effective_ref,
        status="pending",
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    log_path = f"{REMOTE_DL_LOG_DIR}/liuguang-dl-{task.id}.log"
    inner = f"docker pull {shlex.quote(effective_ref)}"
    launcher = f"nohup bash -c {shlex.quote(inner)} > {shlex.quote(log_path)} 2>&1 & echo $!"

    try:
        ssh = _ssh_for(server)
    except Exception as exc:
        task.status = "failed"
        task.error = f"SSH 连接失败: {exc}"
        db.commit()
        raise ValueError(f"SSH 连接失败: {exc}") from exc

    try:
        code, out, err = ssh.exec_command(launcher, timeout=30)
        if code != 0 or not (out or "").strip():
            raise RuntimeError((err or out or "nohup 启动失败").strip()[:300])
        pid = int((out or "").strip().splitlines()[-1])
        task.pid = pid
        task.status = "running"
        db.commit()
    except Exception as exc:
        task.status = "failed"
        task.error = str(exc)[:500]
        db.commit()
        raise ValueError(f"启动拉取失败: {exc}") from exc
    finally:
        ssh.close()

    _spawn_poll_thread(db, task.id, server.id)
    return {"task": task, "duplicated": False}


# === 进度解析 ===

# modelscope: "Downloading [model.safetensors.xx]: 45.2%|...| 12.3G/27.2G"
_RE_MS_PERCENT = re.compile(r"(\d+(?:\.\d+)?)%")
# git clone: "Receiving objects: 45% (12/26), 3.20 MiB | 1.5 MiB/s"
_RE_GIT_PERCENT = re.compile(r"Receiving objects:\s+(\d+(?:\.\d+)?)%")
# docker pull: 各层进度无总百分比；用 "Status: Downloaded newer image" 判完成
_RE_DOCKER_DONE = re.compile(r"Status:\s*Downloaded", re.IGNORECASE)
_RE_DOCKER_EXISTS = re.compile(r"Status:\s*Image is up to date", re.IGNORECASE)


def parse_progress_from_log(log_text: str, kind: str) -> tuple[Optional[int], Optional[str]]:
    """从日志文本解析 (percent, done_marker)。

    - model：取最后一个百分比（modelscope 优先，git 次之）
    - image：docker pull 无总百分比；done_marker 标记完成
    """
    text = log_text or ""
    if kind == "image":
        if _RE_DOCKER_DONE.search(text) or _RE_DOCKER_EXISTS.search(text):
            return 100, "done"
        return None, None
    percents = [float(m) for m in _RE_MS_PERCENT.findall(text)]
    if not percents:
        percents = [float(m) for m in _RE_GIT_PERCENT.findall(text)]
    if not percents:
        return None, None
    return min(99, int(percents[-1])), None


def _tail_remote(ssh: SSHService, path: str, chars: int = LOG_TAIL_CHARS) -> str:
    quoted = shlex.quote(path)
    code, out, _ = ssh.exec_command(f"tail -c {chars} {quoted} 2>/dev/null", timeout=30)
    if code != 0:
        return ""
    return out


def _remote_pid_alive(ssh: SSHService, pid: int) -> bool:
    code, out, _ = ssh.exec_command(f"kill -0 {int(pid)} 2>/dev/null && echo alive", timeout=15)
    return "alive" in (out or "")


def _remote_path_size(ssh: SSHService, path: str) -> Optional[int]:
    quoted = shlex.quote(path)
    code, out, _ = ssh.exec_command(
        f"du -sb {quoted} 2>/dev/null | head -1 | awk '{{print $1}}'", timeout=60
    )
    if code != 0 or not (out or "").strip():
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def _remote_dir_has_weights(ssh: SSHService, path: str) -> bool:
    quoted = shlex.quote(path)
    code, _, _ = ssh.exec_command(
        f"test -d {quoted} && "
        f"find {quoted} -maxdepth 1 \\( -name '*.safetensors' -o -name '*.bin' -o -name '*.pt' \\) "
        f"| head -1 | grep -q ."
    )
    return code == 0


def _remote_image_present(ssh: SSHService, image_ref: str) -> bool:
    from services.deploy_service import image_is_present

    code, out, _ = ssh.exec_command(
        "docker images --format '{{.Repository}}:{{.Tag}}'", timeout=30
    )
    if code != 0:
        return False
    return image_is_present(image_ref, [line.strip() for line in (out or "").splitlines()])


def _finalize_model_task(db: Session, task: DownloadTask, server: Server, ssh: SSHService) -> None:
    """模型下载完成：登记 ModelLocation + 回填 weight_bytes + 按需建 Model 记录。"""
    from services.model_location_service import upsert_location
    from database.models import Model

    dest = task.dest_path or ""
    if not dest or not _remote_dir_has_weights(ssh, dest):
        task.status = "failed"
        task.error = (
            f"下载进程已结束，但目标目录没有权重文件: {dest or '(空)'}。"
            "请查看远端日志确认仓库 id 是否正确。"
        )
        db.commit()
        return

    size = _remote_path_size(ssh, dest)
    model_name = _repo_display_name(task.source_ref)
    model = db.query(Model).filter(Model.name == model_name).first()
    if not model:
        model = Model(name=model_name, path="", gpu_required=1)
        db.add(model)
        db.commit()
        db.refresh(model)
    upsert_location(
        db,
        model_id=model.id,
        server_id=server.id,
        path=dest,
        source="downloaded",
        size_bytes=size,
        verified=True,
    )
    task.status = "done"
    task.progress = 100
    db.commit()
    logger.info("模型下载完成并登记: %s → %s:%s", task.source_ref, server.ip, dest)


def _finalize_image_task(db: Session, task: DownloadTask, server: Server, ssh: SSHService) -> None:
    """镜像拉取完成：登记 ImageVersion + ImageLocation。"""
    from services.image_location_service import register_ref_on_server

    if not _remote_image_present(ssh, task.source_ref):
        task.status = "failed"
        task.error = (
            f"拉取进程已结束，但 docker images 里没有 {task.source_ref}。"
            "请查看远端日志（多为网络/镜像源问题）。"
        )
        db.commit()
        return
    loc = register_ref_on_server(
        db, server.id, task.source_ref, source="pulled", size_bytes=None
    )
    task.status = "done"
    task.progress = 100
    db.commit()
    logger.info("镜像拉取完成并登记: %s → %s (loc=%s)", task.source_ref, server.ip, loc.id if loc else None)


def poll_task(db: Session, task_id: int) -> Optional[dict]:
    """手动触发一次轮询（也由后台线程调用）。返回最新任务状态。"""
    task = db.query(DownloadTask).filter(DownloadTask.id == int(task_id)).first()
    if not task:
        return None
    if task.status not in ("pending", "running"):
        return {"task": task_to_dict(task)}

    server = db.query(Server).filter(Server.id == task.server_id).first()
    if not server:
        task.status = "failed"
        task.error = "server 记录已删除"
        db.commit()
        return {"task": task_to_dict(task)}

    ssh = None
    try:
        ssh = _ssh_for(server)
        log_path = f"{REMOTE_DL_LOG_DIR}/liuguang-dl-{task.id}.log"
        log_tail = _tail_remote(ssh, log_path)
        task.log_tail = log_tail[-LOG_TAIL_CHARS:] if log_tail else None

        percent, done_marker = parse_progress_from_log(log_tail, task.kind)
        if percent is not None:
            task.progress = max(task.progress, percent)

        pid_alive = bool(task.pid) and _remote_pid_alive(ssh, task.pid)

        if done_marker == "done":
            _finalize_image_task(db, task, server, ssh)
        elif task.kind == "model" and not pid_alive:
            # 进程退出后由目录内容判定成败（modelscope 成功行不一定有 100% 标记）
            _finalize_model_task(db, task, server, ssh)
        elif task.kind == "image" and not pid_alive:
            _finalize_image_task(db, task, server, ssh)
        elif not pid_alive:
            # 启动间隙宽限：进程暂不可见时等几个周期再判失败
            grace = getattr(task, "_grace", 0) + 1
            task._grace = grace  # type: ignore[attr-defined]
            if grace >= PID_GRACE_POLLS:
                task.status = "failed"
                task.error = "下载进程提前退出（日志无完成标记）"
                db.commit()
        else:
            task._grace = 0  # type: ignore[attr-defined]
            db.commit()
    except Exception as exc:
        # SSH 抖动不置 failed，下个周期重试；仅记录错误尾巴
        logger.warning("轮询下载任务 %s 失败: %s", task.id, exc)
        task.error = f"轮询失败（将重试）: {exc}"[:300]
        db.commit()
    finally:
        if ssh:
            ssh.close()
    return {"task": task_to_dict(task)}


def cancel_task(db: Session, task_id: int) -> Optional[dict]:
    """取消任务：kill 远端进程（进程组），状态置 canceled。"""
    task = db.query(DownloadTask).filter(DownloadTask.id == int(task_id)).first()
    if not task:
        return None
    if task.status not in ("pending", "running"):
        return {"task": task_to_dict(task), "canceled": False}

    server = db.query(Server).filter(Server.id == task.server_id).first()
    killed = False
    if server and task.pid:
        try:
            ssh = _ssh_for(server)
            try:
                # kill 负 pid 打进程组（nohup bash -c 的子进程一并终止）
                ssh.exec_command(f"kill -- -{int(task.pid)} 2>/dev/null; kill {int(task.pid)} 2>/dev/null", timeout=15)
                killed = True
            finally:
                ssh.close()
        except Exception as exc:
            logger.warning("取消任务 %s 时 SSH 失败: %s", task.id, exc)
    task.status = "canceled"
    db.commit()
    return {"task": task_to_dict(task), "canceled": True, "remote_killed": killed}


def list_tasks(
    db: Session,
    server_id: Optional[int] = None,
    kind: Optional[str] = None,
    active_only: bool = False,
    limit: int = 100,
) -> list[dict]:
    query = db.query(DownloadTask)
    if server_id is not None:
        query = query.filter(DownloadTask.server_id == int(server_id))
    if kind:
        query = query.filter(DownloadTask.kind == kind)
    if active_only:
        query = query.filter(DownloadTask.status.in_(("pending", "running")))
    tasks = query.order_by(DownloadTask.id.desc()).limit(max(1, min(int(limit), 500))).all()

    server_map = {s.id: s for s in db.query(Server).all()}
    return [task_to_dict(t, server_map.get(t.server_id)) for t in tasks]


def _spawn_poll_thread(db_url_session_factory, task_id: int, server_id: int) -> None:
    """启动后台轮询线程；进程重启后由 resume_pending_tasks 兜底重建。"""
    from database.models import SessionLocal

    def _loop():
        from database.models import SessionLocal as SF

        misses = 0
        while True:
            time.sleep(POLL_INTERVAL_SECONDS)
            session = SF()
            try:
                task = session.query(DownloadTask).filter(DownloadTask.id == task_id).first()
                if not task or task.status not in ("pending", "running"):
                    break
                result = poll_task(session, task_id)
                payload = (result or {}).get("task") or {}
                if payload.get("status") in ("done", "failed", "canceled"):
                    break
            except Exception as exc:
                misses += 1
                logger.warning("后台轮询任务 %s 异常(%s/%s): %s", task_id, misses, PID_GRACE_POLLS * 3, exc)
                if misses >= PID_GRACE_POLLS * 3:
                    break
            finally:
                session.close()
        with _ACTIVE_TASK_LOCK:
            _poll_threads.pop(task_id, None)

    with _ACTIVE_TASK_LOCK:
        existing = _poll_threads.get(task_id)
        if existing and existing.is_alive():
            return
        thread = threading.Thread(target=_loop, daemon=True, name=f"dl-poll-{task_id}")
        _poll_threads[task_id] = thread
    thread.start()


def resume_pending_tasks() -> int:
    """服务启动时重建 running 任务的轮询线程（进程重启后 in-flight 不丢）。"""
    from database.models import SessionLocal

    session = SessionLocal()
    count = 0
    try:
        tasks = (
            session.query(DownloadTask)
            .filter(DownloadTask.status.in_(("pending", "running")))
            .all()
        )
        for task in tasks:
            _spawn_poll_thread(SessionLocal, task.id, task.server_id)
            count += 1
    finally:
        session.close()
    if count:
        logger.info("恢复 %s 个进行中的下载任务轮询", count)
    return count
