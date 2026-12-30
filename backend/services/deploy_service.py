import json
import logging
import os
import shlex
import threading
import time
import uuid
from datetime import datetime, timedelta
from database.models import Deployment
from services.ssh_service import SSHService
from services.yaml_service import render_deploy_yaml
from services.model_transfer_service import sync_model_rsync, sync_key_files
from services.template_service import get_template_service
from services.curl_generate_service import generate_health_check_url
from services.prometheus_scrape_service import register_model_target
from api.deploy import update_deployment_status
from database.models import ModelLocation
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

REMOTE_MODEL_DIR = "/opt/models"
REMOTE_YAML_PATH = "/tmp/deploy_chat.yaml"
REMOTE_KEY_DIR = "/opt/keys"

# Common directories to search for models on the target server
REMOTE_MODEL_SEARCH_DIRS = [
    "/opt",
    "/workspace",
    "/data/models",
    "/home",
]

# find 递归深度：3 = <root>/<user>/<model>，4 = <root>/<user>/<subdir>/<model>
# 实测 74 服务器：4 个根全 miss 时 3→0.24s、4→2.8s、5→2.9s、6→2.9s
# 取 4 平衡覆盖度与耗时；如需更深的非标路径，通过 LIUGUANG_MODEL_FIND_MAXDEPTH 覆盖
REMOTE_MODEL_FIND_MAXDEPTH = int(os.environ.get("LIUGUANG_MODEL_FIND_MAXDEPTH", "4"))

# In-memory progress store: {deploy_id: {"step": str, "message": str, "percent": int, "status": str}}
# 注意：进程内 dict，多 worker / 重启会丢失；前端发现拿不到时会回退到查询 Deployment.status
_deploy_progress: dict[int, dict] = {}
_progress_watchers: dict[int, list] = {}
_progress_lock = threading.Lock()


def set_deploy_progress(deploy_id: int, step: str, message: str, percent: int, status: str = "running"):
    payload = {
        "step": step,
        "message": message,
        "percent": percent,
        "status": status,
    }
    with _progress_lock:
        _deploy_progress[deploy_id] = payload
        watchers = list(_progress_watchers.get(deploy_id, []))
        if status in ("done", "failed"):
            _progress_watchers.pop(deploy_id, None)
    # 实时推送：部署终态广播给前端（SSE），中间步骤只推关键节点防噪声
    if status in ("done", "failed"):
        from services import event_bus
        event_bus.emit(
            "deployment.status", deploy_id,
            {"status": status, "step": step, "message": message, "reason": "deploy_progress"},
        )
    for callback in watchers:
        try:
            callback(dict(payload))
        except Exception:
            logger.exception("部署进度回调失败 deploy=%s step=%s", deploy_id, step)


def watch_deploy_progress(deploy_id: int, callback):
    """部署线程每次 set_deploy_progress 时回调。终态（done/failed）后自动摘除。"""
    with _progress_lock:
        _progress_watchers.setdefault(deploy_id, []).append(callback)


def unwatch_deploy_progress(deploy_id: int, callback):
    with _progress_lock:
        watchers = _progress_watchers.get(deploy_id)
        if not watchers:
            return
        _progress_watchers[deploy_id] = [item for item in watchers if item is not callback]
        if not _progress_watchers[deploy_id]:
            _progress_watchers.pop(deploy_id, None)


def get_deploy_progress(deploy_id: int) -> dict | None:
    with _progress_lock:
        progress = _deploy_progress.get(deploy_id)
        return dict(progress) if progress else None


def clear_deploy_progress(deploy_id: int):
    with _progress_lock:
        _deploy_progress.pop(deploy_id, None)
        _progress_watchers.pop(deploy_id, None)


def mark_interrupted_pending_failed(db: Session) -> int:
    """进程重启后，部署线程已死、仍停在 pending 的记录标为 failed。

    生命周期启动中的 starting 不能走这条路径：容器往往还在拉起，
    交给 watch/扫描按真实容器状态校正。
    """
    rows = db.query(Deployment).filter(Deployment.status == "pending").all()
    for dep in rows:
        dep.status = "failed"
    if rows:
        db.commit()
    return len(rows)


def reap_stale_agent_deploy_actions(max_age_minutes: int = 720) -> int:
    """R3 兜底收割：把遗留卡死的部署类智能体动作置为 failed。

    场景（证据：agent_actions 4 次 deploy failed 全是 await_ready pending；
    turn.failed 两次 'deployment 55 not found'）：部署记录已删/服务重启后，
    running 动作没有任何东西会再去终结它，永远悬挂。

    启动时与周期调用均可；只处理 running 状态的部署类动作，
    超过 max_age_minutes（默认 12 小时）才动。
    """
    from database.models import AgentAction, SessionLocal

    cutoff = datetime.utcnow() - timedelta(minutes=max_age_minutes)
    db = SessionLocal()
    reaped = 0
    try:
        stale = (
            db.query(AgentAction)
            .filter(
                AgentAction.status == "running",
                AgentAction.updated_at < cutoff,
                AgentAction.action_type.in_(("deploy", "clone_deployment", "deploy_from_snapshot")),
            )
            .all()
        )
        for action in stale:
            deploy_id = action.deployment_id
            gone = deploy_id is None or (
                db.query(Deployment.id).filter(Deployment.id == deploy_id).first() is None
            )
            reason = (
                f"部署记录 #{deploy_id} 已不存在，动作自动终结（服务重启兜底）"
                if gone
                else f"部署 #{deploy_id} 长时间无进度（>{max_age_minutes} 分钟），动作自动终结"
            )
            action.status = "failed"
            action.error = reason
            action.updated_at = datetime.utcnow()
            reaped += 1
            logger.warning("[reap] %s (action=%s)", reason, action.id)
        if stale:
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("收割卡死动作失败")
    finally:
        db.close()
    return reaped


def _remote_dir_has_weights(ssh: SSHService, path: str) -> bool:
    """目录里要有权重文件才算模型在。空目录（例如只建了文件夹）不能当已存在。"""
    quoted = shlex.quote(path)
    code, _, _ = ssh.exec_command(
        f"test -d {quoted} && "
        f"find {quoted} -maxdepth 1 \\( -name '*.safetensors' -o -name '*.bin' -o -name '*.pt' \\) "
        f"| head -1 | grep -q ."
    )
    return code == 0


def image_ref_key(ref: str) -> str:
    """去掉仓库前缀，只留 org/name:tag，用来判断目标机是否已有同一镜像。"""
    text = (ref or "").strip()
    if not text or "<none>" in text:
        return ""
    last = text.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = text.rsplit(":", 1)
    else:
        name, tag = text, "latest"
    parts = [part for part in name.split("/") if part]
    while parts and ("." in parts[0] or ":" in parts[0] or parts[0] in {"localhost", "docker.io"}):
        parts = parts[1:]
    tail = "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else name)
    return f"{tail}:{tag}".lower()


def image_is_present(requested: str, local_refs: list[str]) -> bool:
    wanted = (requested or "").strip()
    wanted_key = image_ref_key(wanted)
    if not wanted or not wanted_key:
        return False
    for ref in local_refs:
        if ref.strip() == wanted or image_ref_key(ref) == wanted_key:
            return True
    return False


def filter_runtime_images(docker_images_output: str) -> list[str]:
    """只留 vLLM 和 hb-serve，供用户改选已在目标机上的镜像。"""
    found: list[str] = []
    seen: set[str] = set()
    for line in (docker_images_output or "").splitlines():
        ref = line.strip()
        low = ref.lower()
        if not ref or "<none>" in low:
            continue
        if "vllm" not in low and "hb-serve" not in low:
            continue
        if ref in seen:
            continue
        seen.add(ref)
        found.append(ref)
    return found


def missing_image_warning(server_name: str, image: str, local_refs: list[str], error: str | None = None) -> str | None:
    """目标机没有本次镜像时，说明拉取耗时并列出可替换的本地镜像。已有则不提示。"""
    if error:
        return (
            f"没能查看 {server_name} 上的镜像（{error}）。"
            f"如果这台机器没有 {image}，确认后会现场拉取，需要较长时间。"
        )
    if image_is_present(image, local_refs):
        return None
    lines = [
        f"{server_name} 上没有镜像 {image}。确认部署后会现场拉取，需要较长时间。",
    ]
    if local_refs:
        lines.append("这台机器上已有的 vLLM / hb-serve 镜像，可以改用其中之一：")
        lines.extend(f"- {ref}" for ref in local_refs)
    else:
        lines.append("这台机器上没有已有的 vLLM 或 hb-serve 镜像。")
    return "\n".join(lines)


def list_server_runtime_images(server) -> tuple[list[str], str | None]:
    """SSH 到目标机执行 docker images。失败时返回错误说明，不抛给提案。"""
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=getattr(server, "ssh_key", None) or None,
            port=getattr(server, "ssh_port", None) or 22,
        )
        code, out, err = ssh.exec_command("docker images --format '{{.Repository}}:{{.Tag}}'", timeout=30)
    except Exception as exc:
        return [], str(exc)
    finally:
        if ssh:
            ssh.close()
    if code != 0:
        detail = (err or out or "docker images 失败").strip()
        return [], detail[:200]
    return filter_runtime_images(out), None


def _normalize_model_path(path: str) -> str:
    """横线和下划线视为同一路径，用来认出 qw3-5 和 qw3_5 这种登记笔误。"""
    return (path or "").rstrip("/").replace("-", "_")


# R3 分级就绪超时：大模型首次加载（权重进显存 + CUDA graph 编译）动辄十几分钟，
# 固定 10 分钟会把 70GB 模型误杀；按 weight_bytes 分档（证据：消息 49/59 抱怨
# 「卡10个小时」与「传镜像和模型确实需要很多时间」并存——既要上限也要分档）。
def readiness_timeout_for_weight(weight_bytes: int | None) -> int:
    """按模型体积返回就绪等待上限（秒）。"""
    if not weight_bytes or weight_bytes <= 0:
        return 900  # 未知体积给中档 15 分钟
    gb = weight_bytes / (1024 ** 3)
    if gb >= 60:
        return 2400  # ≥60GB：40 分钟
    if gb >= 20:
        return 1500  # 20–60GB：25 分钟
    return 900       # <20GB：15 分钟


def pick_weighted_model_dir(candidates: list[str], preferred: str | None = None) -> str | None:
    """在已经确认有权重的目录里选一个。登记路径的横线/下划线写法优先。"""
    found = [path for path in candidates if path]
    if not found:
        return None
    if preferred:
        target = _normalize_model_path(preferred)
        for path in found:
            if _normalize_model_path(path) == target:
                return path
    return found[0]


def _search_model_on_server(ssh: SSHService, model_name: str, preferred: str | None = None) -> str | None:
    """在目标服务器上搜索模型目录。同名目录都要看，空目录不能挡住后面的真路径。"""
    weighted: list[str] = []
    for search_dir in REMOTE_MODEL_SEARCH_DIRS:
        cmd = (
            f"find {shlex.quote(search_dir)} -maxdepth {REMOTE_MODEL_FIND_MAXDEPTH} "
            f"-type d -name {shlex.quote(model_name)} 2>/dev/null"
        )
        _, output, _ = ssh.exec_command(cmd, timeout=60)
        for found_path in [line.strip() for line in (output or "").splitlines() if line.strip()]:
            if _remote_dir_has_weights(ssh, found_path):
                weighted.append(found_path)
            else:
                logger.info(f"跳过空模型目录: {found_path}")
    chosen = pick_weighted_model_dir(weighted, preferred)
    if chosen:
        logger.info(f"在目标服务器找到模型: {chosen}")
    return chosen


def _run_deployment_impl(
    db: Session,
    deploy_id: int,
    server,
    model,
    image: str,
    port: int,
    gpus: str,
    consul_host: str,
    consul_token: str,
    service_name: str,
    template_name: str = "",
    service_type: str = "chat",
    api_key: str = "",
    protocol: str = "http",
    consul_port: int = 8500,
    allow_consul: bool = False,
    extra_env: dict | None = None,
):
    """实际执行部署逻辑 (内部函数, 由后台线程调用)"""
    gpu_list = gpus.split(",")
    tp_size = len(gpu_list)
    ssh = None
    container_started = False  # docker run 提交过才有失败清理的意义

    try:
        # 1. 校验 GPU 是否空闲
        set_deploy_progress(deploy_id, "check_gpu", "正在校验 GPU 状态...", 5)
        logger.info(f"[部署 {deploy_id}] 步骤1: 校验 GPU 空闲")
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )

        exit_code, output, error = ssh.exec_command(
            "nvidia-smi --query-gpu=index,memory.used,memory.total --format=csv,noheader"
        )
        if exit_code != 0:
            raise RuntimeError(f"无法获取 GPU 状态: {error}")

        gpu_lines = output.strip().split("\n")
        # 先收集 nvidia-smi 报告的全部 index；请求的卡号必须在其中
        # （此前 GPU 8 在 8 卡机上静默通过校验，docker run 时才报错）
        available_indexes = set()
        for line in gpu_lines:
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3 and parts[0]:
                available_indexes.add(parts[0])
        for gpu_id in gpu_list:
            gpu_id = gpu_id.strip()
            if gpu_id not in available_indexes:
                raise RuntimeError(
                    f"GPU {gpu_id} 在目标服务器上不存在"
                    f"（可用: {','.join(sorted(available_indexes, key=lambda x: int(x) if x.isdigit() else 0))}）"
                )
            for line in gpu_lines:
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3 and parts[0] == gpu_id:
                    try:
                        used = int(parts[1].replace(" MiB", ""))
                    except ValueError:
                        # GPU 错误态输出 [N/A]：按不可用处理而非崩溃
                        raise RuntimeError(f"GPU {gpu_id} 状态异常 (占用信息不可读: {parts[1]})")
                    if used > 100:
                        raise RuntimeError(f"GPU {gpu_id} 已被占用 (已使用 {used} MiB)")

        # 2. 校验 Port 是否占用
        set_deploy_progress(deploy_id, "check_port", f"正在检查端口 {port} 是否占用...", 15)
        logger.info(f"[部署 {deploy_id}] 步骤2: 校验 Port {port} 是否占用")
        # 精确匹配行尾端口：裸 grep :{port} 会把 8000 误判到 :18000/:80001
        # ss 不存在时管道退出码来自 grep（空输入=1）→ 会误判空闲，先确认工具在
        exit_code, output, error = ssh.exec_command(
            f"command -v ss >/dev/null 2>&1 && ss -tlnp | grep -E ':{int(port)}\\s'"
        )
        if exit_code == 0:
            raise RuntimeError(f"Port {port} 已被占用")
        if "ss" not in output and exit_code != 1:
            # grep 无匹配退出码恰为 1；其余非零退出码说明检查本身失败
            logger.warning(f"[部署 {deploy_id}] 端口检查命令异常 (exit={exit_code}): {error[:200]}")

        # 3. 检查模型是否存在 / 同步
        set_deploy_progress(deploy_id, "check_model", "正在检查模型是否存在...", 25)
        logger.info(f"[部署 {deploy_id}] 步骤3: 检查/同步模型")

        # 优先使用已登记的 ModelLocation（手动登记或部署时登记的路径）
        remote_model_path = None
        registered_loc = (
            db.query(ModelLocation)
            .filter(ModelLocation.model_id == model.id, ModelLocation.server_id == server.id)
            .first()
        )
        registered_path = registered_loc.path if registered_loc else ""
        if registered_loc and _remote_dir_has_weights(ssh, registered_loc.path):
            remote_model_path = registered_loc.path
            logger.info(f"[部署 {deploy_id}] 使用登记路径: {remote_model_path}")
            registered_loc.last_seen_at = datetime.utcnow()
            registered_loc.verified = 1
            db.commit()
        elif registered_loc:
            logger.warning(
                f"[部署 {deploy_id}] 登记路径 {registered_loc.path} 不存在或为空目录, 改为搜索"
            )
            if registered_loc.verified:
                registered_loc.verified = 0
                db.commit()

        if not remote_model_path:
            remote_model_path = _search_model_on_server(ssh, model.name, preferred=registered_path or None)
            if remote_model_path:
                from services.model_location_service import upsert_location
                upsert_location(
                    db,
                    model_id=model.id,
                    server_id=server.id,
                    path=remote_model_path,
                    source="discovered",
                    verified=True,
                )
                if model.path and registered_path and model.path == registered_path:
                    model.path = remote_model_path
                    db.commit()

        remote_key_dir = f"{REMOTE_KEY_DIR}/{model.name}"

        if remote_model_path:
            set_deploy_progress(deploy_id, "check_model_done", f"模型已存在: {remote_model_path}", 30)
            logger.info(f"[部署 {deploy_id}] 目标服务器已有模型: {remote_model_path}")
        else:
            logger.info(f"[部署 {deploy_id}] 模型未找到, 开始同步到 {REMOTE_MODEL_DIR}")
            if registered_path:
                raise RuntimeError(
                    f"服务器 {server.name} 上登记的路径没有权重文件: {registered_path}。"
                    "同名目录里也没有找到 safetensors、bin 或 pt。"
                    "请把模型分布改成这台机器上真正的权重目录后再部署。"
                )
            if not model.path or not os.path.exists(model.path):
                raise RuntimeError(
                    f"目标服务器上没有找到模型 {model.name} 的权重。"
                    f"控制机上也没有可同步的目录（记录的路径是 {model.path or '空'}）。"
                    "请先在模型分布里登记这台服务器上的真实路径。"
                )

            remote_model_path = f"{REMOTE_MODEL_DIR}/{model.name}"

            # Use new model_transfer_service with rsync + scp fallback
            set_deploy_progress(deploy_id, "sync_model", "正在同步模型 (rsync)...", 30)
            transfer_id = str(uuid.uuid4())
            transfer = sync_model_rsync(
                transfer_id=transfer_id,
                model_name=model.name,
                local_path=model.path,
                remote_host=server.ip,
                remote_user=server.ssh_user,
                remote_key_content=server.ssh_key,
                remote_path=remote_model_path,
                ssh_port=server.ssh_port,
            )
            if transfer.status == "failed":
                raise RuntimeError(f"模型同步失败: {transfer.error}")
            set_deploy_progress(deploy_id, "sync_model_done", "模型同步完成", 70)

        # 3.5 同步 key 文件
        if model.key_path and os.path.exists(model.key_path):
            set_deploy_progress(deploy_id, "sync_key", "正在同步 key 文件...", 75)
            logger.info(f"[部署 {deploy_id}] 步骤3.5: 同步 key 文件到远程")
            try:
                remote_key_target = f"{remote_key_dir}"
                exit_code, output, error = ssh.exec_command(f"mkdir -p {shlex.quote(remote_key_target)}")
                if exit_code != 0:
                    raise RuntimeError(f"创建 key 目录失败: {error}")

                # Use model_transfer_service
                sync_key_files(
                    local_key_path=model.key_path,
                    remote_key_dir=remote_key_target,
                    remote_host=server.ip,
                    remote_user=server.ssh_user,
                    remote_key_content=server.ssh_key,
                    ssh_port=server.ssh_port,
                )
            except Exception as e:
                raise RuntimeError(f"key 文件同步失败: {str(e)}")
        else:
            logger.info(f"[部署 {deploy_id}] 未配置 key 文件或路径不存在, 跳过")

        # 4. 渲染 YAML
        set_deploy_progress(deploy_id, "render_yaml", "正在生成部署配置...", 80)
        logger.info(f"[部署 {deploy_id}] 步骤4: 渲染部署模板")

        model_name_for_render = model.name
        try:
            ts = get_template_service()
            tpl = ts.resolve_deploy_template(template_name, image, service_type)
            template_name = tpl.name
            # 现网 vLLM 镜像 ENTRYPOINT 是 vllm serve。克隆会显式传入真实写法；
            # 新建部署默认走 serve，避免 python3 -m 把容器打退出。
            serve_style_default = template_name in ("vllm-chat", "vllm-embedding")
            params = {
                        "image": image,
                        "gpus": gpus,
                        "model_path": remote_model_path,
                        "model_name": model_name_for_render,
                        "port": port,
                        "tp_size": tp_size,
                        # Template meta required_env uses OpenAI-style names; Jinja uses model_path/model_name/port/tp_size
                        "MODEL": f"/workspace/{model_name_for_render}",
                        "TENSOR_PARALLEL_SIZE": tp_size,
                        "consul_host": consul_host if allow_consul else "",
                        "consul_token": consul_token,
                        "consul_port": consul_port,
                        "service_name": service_name,
                        "key_path": f"{remote_key_dir}" if model.key_path else "",
                        "gpu_list": gpu_list,
                        "allow_consul": str(allow_consul).lower(),
                        "api_key": api_key,
                        "protocol": protocol,
                        "vllm_command": [],
                        "is_vllm_serve_style": serve_style_default,
                        # 额外挂载 / 额外环境变量（来自源部署 yaml_content 解析；
                        # 普通新建部署为空，模板 {% if %} 跳过）
                        "extra_volumes": [],
                        "extra_env_list": [],
            }
            # extra_env 中带 vllm_command / is_vllm_serve_style / source_model_path 等时优先使用
            # （来自 prepare_clone_deployment / prepare_deploy_from_snapshot / 标准方案部署组装的 payload）
            if extra_env and isinstance(extra_env, dict):
                apply_extra_env_to_params(
                    params,
                    extra_env,
                    model_name=model_name_for_render,
                    src_model_host_path=remote_model_path,
                    port=port,
                )
            if extra_env:
                params.update(extra_env)

            errors = ts.validate_params(template_name, params)
            if errors:
                raise ValueError(f"模板参数校验失败: {'; '.join(errors)}")
            yaml_content = ts.render_template(template_name, params)
            # 渲染结果必须能变成 docker run，否则不要上传到服务器
            build_docker_run_command(yaml_content, gpu_mode=detect_gpu_launch_mode(ssh))
        except ValueError:
            raise

        # 5. 上传 YAML
        set_deploy_progress(deploy_id, "upload_yaml", "正在上传配置文件...", 85)
        logger.info(f"[部署 {deploy_id}] 步骤5: 上传 YAML 到远程服务器")
        ssh.upload_content(yaml_content, REMOTE_YAML_PATH)

        # 6. 直接 docker run。不调用 das-start（它会注入非法 extra host，导致容器起不来）
        set_deploy_progress(deploy_id, "start_service", "正在启动容器...", 90)
        logger.info("[部署 %s] 步骤6: docker run", deploy_id)
        docker_cmd = build_docker_run_command(yaml_content, gpu_mode=detect_gpu_launch_mode(ssh))
        exit_code, output, error = ssh.exec_command(docker_cmd, timeout=1800)
        if exit_code != 0:
            detail = (error or output or "").strip() or f"exit_code={exit_code}"
            detail = detail[-800:]
            logger.error("[部署 %s] 容器启动失败 exit=%s: %s", deploy_id, exit_code, detail)
            set_deploy_progress(deploy_id, "failed", f"容器启动失败: {detail}", 100, "failed")
            update_deployment_status(db, deploy_id, "failed", yaml_content)
            raise RuntimeError(f"容器启动失败: {detail}")
        container_started = True

        # docker run 返回 0 只说明容器被创建。--restart always 时进程已崩溃也会短暂显示 running。
        # 必须看到一次真实请求成功，才算部署完成。
        ready_timeout = readiness_timeout_for_weight(getattr(model, "weight_bytes", None))
        set_deploy_progress(
            deploy_id,
            "wait_ready",
            f"正在等待模型启动，并做一次请求测试（最长 {ready_timeout // 60} 分钟，超时自动判定失败）...",
            92,
        )
        served_model_id = wait_until_service_ready(
            ssh,
            deploy_id=deploy_id,
            service_name=service_name,
            port=port,
            service_type=service_type,
            model_name=model_name_for_render,
            api_key=api_key,
            timeout_seconds=ready_timeout,
        )

        # 7. 更新数据库状态
        health_url = generate_health_check_url(server.ip, port, service_type, protocol)
        deploy_record = db.query(Deployment).filter(Deployment.id == deploy_id).first()
        if deploy_record:
            deploy_record.template_name = template_name or None
            deploy_record.service_type = service_type
            deploy_record.health_status = "starting"
            deploy_record.health_reachability = "unknown"
            deploy_record.health_url = health_url
            deploy_record.api_key = api_key or None
            deploy_record.model_name = model.name
            deploy_record.protocol = protocol
            deploy_record.probe_endpoint = health_url
            # 探测真实可用的 served-model-name（可能与登记名不同，如克隆部署的
            # --served-model-name qwen3.6-35b-a3b）。回写后健康检查 / curl 生成
            # 直接用它，不再猜名字。
            if served_model_id:
                deploy_record.detected_model_name = served_model_id

        # 8. 更新状态
        set_deploy_progress(deploy_id, "done", "请求测试通过，服务已就绪", 100, "done")
        # 成功后用容器真实 inspect JSON 落 yaml_content（与容器扫描 _sync_deployment_status
        # 同口径）：方案库保存 / 克隆 / 标准方案沉淀都从这里解析 argv/env/mounts，
        # 渲染模板解析不出 vLLM 参数，会让沉淀档案的参数被空值覆盖。抓取失败时保留模板兜底。
        final_yaml = yaml_content
        try:
            inspect_info = ssh.inspect_container(service_name)
            if inspect_info:
                inspect_info["gpu_ids"] = [str(g).strip() for g in gpu_list if str(g).strip()]
                final_yaml = json.dumps(inspect_info, indent=2, ensure_ascii=False)
        except Exception as exc:
            logger.warning("[部署 %s] 容器 inspect 抓取失败，保留渲染模板: %s", deploy_id, exc)
        update_deployment_status(db, deploy_id, "running", final_yaml)
        db.commit()
        try:
            register_model_target(server.ip, port, protocol or "http")
        except Exception as exc:
            logger.warning("登记 Prometheus 探测失败 deploy=%s: %s", deploy_id, exc)
        # 标准方案沉淀：成功部署的参数回写 StandardProfile（锁定档案只加计数）。
        # 失败不阻断部署主流程。
        try:
            from services.standard_profile_service import sediment_from_success
            deploy_record = deploy_record or db.query(Deployment).filter(Deployment.id == deploy_id).first()
            if deploy_record:
                sediment_from_success(db, deploy_record, server)
        except Exception as exc:
            logger.warning("标准方案沉淀失败 deploy=%s: %s", deploy_id, exc)
        # 协同：部署成功使用过登记路径 → Model.path 若为空，从 ModelLocation 回填
        # （保证"模型路径"在 UI / 后续部署里立即可见）
        try:
            from services.model_location_service import sync_model_path
            sync_model_path(db, model.id)
        except Exception as exc:
            logger.warning("部署后同步 Model.path 失败 model=%s: %s", model.id, exc)
        logger.info(f"[部署 {deploy_id}] 部署成功")

    except Exception as e:
        set_deploy_progress(deploy_id, "failed", str(e), 100, "failed")
        logger.error(f"[部署 {deploy_id}] 部署失败: {str(e)}")
        update_deployment_status(db, deploy_id, "failed")
        # docker run 已提交但等待就绪期间 SSH 断连等异常会让容器带
        # --restart always 留在目标机上占 GPU/端口，UI 却显示失败无从停止。
        # best-effort 重连清理；清不掉也不阻断失败上报（容器扫描的残留
        # 清理会兜底回收）。超时路径（wait_until_service_ready 主动保留
        # 容器）由异常类型区分，不做清理。
        is_timeout_keep = "等待就绪超时" in str(e)
        if container_started and not is_timeout_keep:
            try:
                cleanup_ssh = SSHService(
                    host=server.ip,
                    username=server.ssh_user,
                    key_content=server.ssh_key or None,
                    port=getattr(server, "ssh_port", None) or 22,
                )
                try:
                    cleanup_ssh.exec_command(
                        f"docker rm -f {shlex.quote(service_name)}", timeout=60
                    )
                finally:
                    cleanup_ssh.close()
            except Exception as cleanup_exc:
                logger.warning(
                    "[部署 %s] 失败后清理容器未成功（残留容器将被扫描回收）: %s",
                    deploy_id, cleanup_exc,
                )
        raise
    finally:
        if ssh:
            ssh.close()


_STARTUP_HINTS = (
    ("Address already in use", "端口已被占用。请换一个端口后重新部署。Kubernetes 节点上，42002 这类端口可能被 kube-apiserver 当作连接 etcd 的源端口，不一定显示成正在监听。"),
    ("Errno 98", "端口已被占用。请换一个端口后重新部署。Kubernetes 节点上，42002 这类端口可能被 kube-apiserver 当作连接 etcd 的源端口，不一定显示成正在监听。"),
    ("unrecognized arguments", "当前镜像不支持这条启动参数。请按该镜像的版本修改启动命令，或换用匹配的镜像。"),
    ("unknown or invalid runtime name", "这台机器没有登记 nvidia runtime。应使用 --gpus，而不是 --runtime nvidia。"),
    ("could not select device driver", "这台机器的 Docker 不支持 --gpus。应使用 --runtime nvidia。"),
    ("CUDA out of memory", "显存不足。请换一张空闲 GPU，或先停掉占用这张卡的其他容器。"),
    ("OutOfMemoryError", "显存不足。请换一张空闲 GPU，或先停掉占用这张卡的其他容器。"),
    ("Engine core initialization failed", "vLLM 引擎初始化失败（worker 常被系统直接杀死而不留日志）。最常见原因是宿主机内存不足被 OOM Killer 杀掉——请检查 dmesg 中 'Killed process' 记录与容器 OOMKilled 状态；若用了投机解码(--speculative-config)，其主机侧缓存每张卡可达 10GB+，可先去掉该参数重试。"),
)


_PROBLEM_LINE_NEEDLES = (
    "Address already in use",
    "Errno 98",
    "unrecognized arguments",
    "unknown or invalid runtime name",
    "could not select device driver",
    "CUDA out of memory",
    "OutOfMemoryError",
    "Traceback",
    "OSError",
    "RuntimeError",
    "ValueError",
    "Error:",
    "[ERROR]",
    "[ALERT]",
    "sock.bind",
)


def startup_failure_advice(log_text: str, port: int | None = None) -> str:
    """从容器日志里挑出第一条能指导改方案的说明。没有命中时返回空字符串。"""
    text = log_text or ""
    port_prefix = f"当前端口是 {int(port)}。" if port else ""
    for marker, advice in _STARTUP_HINTS:
        if marker in text:
            if marker in ("Address already in use", "Errno 98"):
                return port_prefix + advice
            return advice
    return ""


def _startup_log_is_fatal(log_text: str) -> bool:
    return bool(startup_failure_advice(log_text))


def extract_problem_log(log_text: str, limit: int = 1200) -> str:
    """抽出能看出启动失败原因的日志，丢掉 vLLM 横幅。"""
    lines = [line.rstrip() for line in (log_text or "").splitlines()]
    chosen: list[str] = []
    seen: set[str] = set()
    for index, line in enumerate(lines):
        if not any(needle in line for needle in _PROBLEM_LINE_NEEDLES):
            continue
        window = lines[max(0, index - 2): index + 3]
        for item in window:
            stripped = item.strip()
            if not stripped or any(ch in item for ch in "▄▀█"):
                continue
            if stripped in seen:
                continue
            seen.add(stripped)
            chosen.append(stripped)
    text = "\n".join(chosen).strip()
    if text:
        return text[-limit:]
    plain = [line.strip() for line in lines if line.strip() and not any(ch in line for ch in "▄▀█")]
    return "\n".join(plain[-12:]).strip()[-limit:]


def format_startup_failure(log_text: str, *, port: int | None = None) -> str:
    """失败说明把修改建议放在前面，后面附上能定位问题的日志。"""
    advice = startup_failure_advice(log_text, port=port)
    if not advice:
        advice = "请根据问题日志检查启动参数、镜像、GPU 与宿主机内存后再重新部署。"
    excerpt = extract_problem_log(log_text) or "（没有抓到容器日志）"
    return f"修改建议:\n{advice}\n\n问题日志:\n{excerpt}"


def _read_container_logs(ssh, quoted_name: str, tail: int = 400) -> str:
    _, logs, err = ssh.exec_command(f"docker logs --tail {int(tail)} {quoted_name}", timeout=30)
    return "\n".join(part.strip() for part in ((logs or ""), (err or "")) if part and part.strip())


def _discover_served_model_ids(ssh, port: int, api_key: str) -> list[str]:
    """GET /v1/models 拿服务真实注册的模型 id（served-model-name 可能与平台登记名不同）。

    模型还在加载时接口不存在/连不上 → 返回 []（调用方继续轮询）。
    """
    headers = ""
    if api_key:
        headers = "-H " + shlex.quote(f"Authorization: Bearer {api_key}")
    cmd = (
        f"curl -sS -m 10 {headers} "
        f"http://127.0.0.1:{int(port)}/v1/models"
    )
    try:
        code, out, _ = ssh.exec_command(cmd, timeout=20)
    except Exception:
        return []
    if code != 0 or not (out or "").strip():
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    ids = []
    for item in items:
        if isinstance(item, dict):
            mid = item.get("id")
            if isinstance(mid, str) and mid.strip():
                ids.append(mid.strip())
    return ids


def _probe_service_request(ssh, port: int, service_type: str, model_name: str, api_key: str) -> str | None:
    """在目标机器本机打一次真实请求。模型还在加载时连接失败，返回 None。

    先 GET /v1/models 拿真实 served id（克隆部署常带 --served-model-name，
    与平台登记名不同；此前用登记名探测 404 → 600s 超时误删好容器）。
    /v1/models 不可用时退回旧候选 ["/workspace/<name>", name]。

    返回探测成功的模型 id（用于回写 detected_model_name），失败返回 None。
    """
    model_ids = _discover_served_model_ids(ssh, port, api_key)
    if not model_ids:
        model_ids = [f"/workspace/{model_name}", model_name]
    kind = (service_type or "chat").strip().lower()
    headers = "-H 'Content-Type: application/json'"
    if api_key:
        headers += " -H " + shlex.quote(f"Authorization: Bearer {api_key}")
    for model_id in model_ids:
        if kind == "embedding":
            path = "/v1/embeddings"
            body = json.dumps({"model": model_id, "input": "hi"}, ensure_ascii=False)
        elif kind == "rerank":
            path = "/v1/rerank"
            body = json.dumps({"model": model_id, "query": "hi", "documents": ["hi"]}, ensure_ascii=False)
        else:
            path = "/v1/chat/completions"
            body = json.dumps(
                {"model": model_id, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1},
                ensure_ascii=False,
            )
        cmd = (
            f"curl -sS -m 20 -o /dev/null -w '%{{http_code}}' "
            f"http://127.0.0.1:{int(port)}{path} {headers} -d {shlex.quote(body)}"
        )
        try:
            code, out, _ = ssh.exec_command(cmd, timeout=30)
        except Exception:
            return None
        if code == 0 and (out or "").strip() == "200":
            return model_id
    return None


def wait_until_service_ready(
    ssh,
    *,
    deploy_id: int,
    service_name: str,
    port: int,
    service_type: str,
    model_name: str,
    api_key: str = "",
    timeout_seconds: int = 600,
) -> str:
    """轮询容器日志和一次请求，直到服务真的可用，或日志里已经是启动失败。

    返回探测成功使用的模型 id（真实 served-model-name）；调用方应回写
    deployment.detected_model_name，后续健康检查 / curl 生成不再依赖登记名。
    """
    quoted_name = shlex.quote(service_name)
    deadline = time.time() + timeout_seconds
    restarting_polls = 0
    fatal_log = ""
    while time.time() < deadline:
        status_code, status_out, status_err = ssh.exec_command(
            f"docker inspect -f '{{{{.State.Status}}}}' {quoted_name}",
            timeout=30,
        )
        container_status = (status_out or "").strip()
        log_text = _read_container_logs(ssh, quoted_name)
        if _startup_log_is_fatal(log_text):
            fatal_log = log_text
        if fatal_log or container_status in ("exited", "dead"):
            if not fatal_log:
                fatal_log = _read_container_logs(ssh, quoted_name, tail=800)
            _fail_unready_container(
                ssh, quoted_name, deploy_id, fatal_log or log_text or status_err or container_status, port=port
            )
        if container_status == "restarting":
            restarting_polls += 1
            if restarting_polls >= 3:
                if not fatal_log:
                    fatal_log = _read_container_logs(ssh, quoted_name, tail=800)
                _fail_unready_container(
                    ssh, quoted_name, deploy_id, fatal_log or log_text or "容器反复重启", port=port
                )
        else:
            restarting_polls = 0
        if status_code == 0 and container_status == "running":
            probe_model_id = _probe_service_request(
                ssh, port, service_type, model_name, api_key
            )
            if probe_model_id:
                return probe_model_id
        remain = max(0, int(deadline - time.time()))
        set_deploy_progress(
            deploy_id,
            "wait_ready",
            f"正在等待模型启动，并做一次请求测试（剩余约 {max(1, remain // 60)} 分钟）...",
            95,
        )
        time.sleep(5)
    fatal_log = fatal_log or _read_container_logs(ssh, quoted_name, tail=800)
    remain_hint = f"，已等满 {timeout_seconds // 60} 分钟上限" if timeout_seconds >= 60 else ""
    # 超时 ≠ 启动失败：大模型冷加载可能真的需要更久。保留容器供人工确认
    # （此前 _fail_unready_container 第一行就 docker rm -f，文案却说「容器已
    # 保留」，用户去日志页什么也看不到）。用普通 RuntimeError 走失败落库，
    # 不删容器。
    detail = format_startup_failure(
        fatal_log or f"等待就绪超时{remain_hint}，请求测试没有成功。容器已保留（不再自动删除），可在日志页排查后重试",
        port=port,
    )
    logger.error("[部署 %s] 模型未就绪(超时保留容器): %s", deploy_id, detail)
    raise RuntimeError(detail)


def _detect_host_oom(ssh, quoted_name: str) -> str:
    """容器 worker 被宿主机 OOM Killer 杀掉时不留 Python 日志，需主动探测。

    依据：docker inspect OOMKilled=true，或 dmesg 里有 Killed process 且命中
    vLLM worker 进程名。返回诊断文本（空串 = 非 OOM）。
    """
    _, inspect_out, _ = ssh.exec_command(
        f"docker inspect -f '{{{{.State.OOMKilled}}}} {{{{.State.Status}}}}' {quoted_name}", timeout=15
    )
    parts = (inspect_out or "").split()
    oom_killed = bool(parts) and parts[0].lower() == "true"
    status = parts[1] if len(parts) > 1 else ""
    if not oom_killed and status != "running":
        # 已退出但未标记 OOM：查内核日志确认（docker inspect 在重启间隙可能漏标）
        _, dmesg_out, _ = ssh.exec_command(
            "dmesg -T 2>/dev/null | grep -i 'killed process' | tail -3", timeout=15
        )
        if "VLLM" in (dmesg_out or "") or "vllm" in (dmesg_out or ""):
            oom_killed = True
    if not oom_killed:
        return ""
    _, mem_out, _ = ssh.exec_command(
        "free -g | awk 'NR==2{print \"总内存 \" $2 \"GB, 已用 \" $3 \"GB, 可用 \" $7 \"GB\"}'", timeout=15
    )
    return (
        "宿主机内存不足：容器 worker 进程被系统 OOM Killer 杀死（容器日志只会显示"
        " 'Engine core initialization failed'，没有具体原因）。"
        f"宿主机内存: {(mem_out or '').strip() or '未知'}。"
        "若启动参数带 --speculative-config（投机解码），其主机侧缓存每张卡可达 10GB+，"
        "TP=8 时合计可达 90GB+，建议先去掉投机解码参数重新部署，或换更大内存的机器。"
    )


def _fail_unready_container(ssh, quoted_name: str, deploy_id: int, log_text: str, port: int | None = None) -> None:
    ssh.exec_command(f"docker rm -f {quoted_name}", timeout=60)
    oom_detail = ""
    try:
        oom_detail = _detect_host_oom(ssh, quoted_name)
    except Exception as exc:  # OOM 探测失败不影响主错误
        logger.warning("[部署 %s] OOM 探测失败: %s", deploy_id, exc)
    detail = oom_detail or format_startup_failure(log_text, port=port)
    logger.error("[部署 %s] 模型未就绪: %s", deploy_id, detail)
    raise RuntimeError(detail)


def detect_gpu_launch_mode(ssh) -> str:
    """按这台机器的 Docker 选择 GPU 注入方式。

    75 这类机器把 nvidia 登记成 runtime，--gpus 会报 could not select device driver。
    90 只装了 nvidia-container-runtime 二进制、没有登记 runtime，--runtime nvidia
    会报 unknown or invalid runtime name，要用 --gpus。
    """
    try:
        code, out, _ = ssh.exec_command("docker info --format '{{json .Runtimes}}'", timeout=20)
    except Exception:
        logger.warning("读取 Docker runtime 失败，改用 --gpus")
        return "gpus"
    if code == 0 and '"nvidia"' in (out or ""):
        return "runtime"
    return "gpus"


def build_docker_run_command(yaml_content: str, gpu_mode: str = "runtime") -> str:
    """把容器 YAML 转成 docker run，不经过 das-start。

    das-start 会自行注入 extra_hosts，IP 不合法时容器根本起不来。
    这里只使用 YAML 里的镜像、挂载、环境变量、GPU 和 command。
    """
    import yaml

    spec = yaml.safe_load(yaml_content) or {}
    if not isinstance(spec, dict):
        raise RuntimeError("部署配置无法解析")
    name = str(spec.get("name") or "").strip()
    image = str(spec.get("image") or "").strip()
    if not name or not image:
        raise RuntimeError("部署配置缺少容器名或镜像")

    require = spec.get("require") if isinstance(spec.get("require"), dict) else {}
    gpu_spec = require.get("gpus") if isinstance(require.get("gpus"), dict) else {}
    devices = gpu_spec.get("device") or []
    if isinstance(devices, str):
        devices = [part.strip() for part in devices.split(",") if part.strip()]
    elif isinstance(devices, (int, float)):
        devices = [str(int(devices))]
    else:
        devices = [str(item).strip() for item in devices if str(item).strip()]

    run_args = ["docker", "run", "-d", "--name", name]
    network = str(spec.get("network") or "host").strip()
    if network:
        run_args += ["--network", network]
    restart = str(spec.get("restart") or "always").strip()
    if restart:
        run_args += ["--restart", restart]
    shm = spec.get("shm_size")
    if shm:
        run_args += ["--shm-size", str(shm)]
    # runtime：--runtime nvidia + NVIDIA_VISIBLE_DEVICES（75）。
    # gpus：--gpus device=...（90，runtime 名 nvidia 未登记）。
    env_items = [str(item).strip() for item in (spec.get("environment") or []) if str(item).strip()]
    if devices:
        if gpu_mode == "gpus":
            run_args += ["--gpus", "device=" + ",".join(devices)]
        else:
            run_args += ["--runtime", "nvidia"]
            if not any(item.startswith("NVIDIA_VISIBLE_DEVICES=") for item in env_items):
                env_items.append("NVIDIA_VISIBLE_DEVICES=" + ",".join(devices))
    for volume in spec.get("volumes") or []:
        text = str(volume).strip()
        if text:
            run_args += ["-v", text]
    for text in env_items:
        run_args += ["-e", text]
    entrypoint = spec.get("entrypoint")
    if isinstance(entrypoint, list) and entrypoint:
        run_args += ["--entrypoint", str(entrypoint[0])]
        # 其余 entrypoint 片段并入 command 前面
        extra_entry = [str(part) for part in entrypoint[1:]]
    else:
        extra_entry = []
    run_args.append(image)
    command = spec.get("command") or []
    if isinstance(command, str):
        command = shlex.split(command)
    run_args.extend(extra_entry)
    run_args.extend(str(part) for part in command)

    # 同名残留容器（上次启动失败留下的）先清掉；不存在时 rm 非 0，不阻断启动
    remove = " ".join(shlex.quote(part) for part in ["docker", "rm", "-f", name])
    run = " ".join(shlex.quote(part) for part in run_args)
    return f"{remove} >/dev/null 2>&1 || true; {run}"


def apply_extra_env_to_params(
    params: dict,
    extra_env: dict,
    *,
    model_name: str,
    src_model_host_path: str,
    port: int,
) -> None:
    """把 extra_env（克隆/快照/标准方案来源）合并进模板渲染参数。

    真实部署与命令预览共用此函数，保证渲染出的 YAML 完全一致：
    - vllm_command / is_vllm_serve_style / source_model_path / extra_volumes 从 dict 中弹出，
      不进入最终 params.update；
    - 其余键转 "K=V" 塞给模板 extra_env_list（模板自身渲染的键除外）；
    - vllm_command 会做路径重写（源模型前缀 → /workspace/<name>）与端口对齐。
    """
    vc = extra_env.pop("vllm_command", None) or extra_env.get("VLLM_COMMAND")
    iss = extra_env.pop("is_vllm_serve_style", None)
    # 源部署的模型宿主路径前缀（容器内可能挂到 /opt/models/...），
    # 用于把 --chat-template 等子路径重写为新容器内 /workspace/<name> 路径
    src_model_path = extra_env.pop("source_model_path", None) or ""
    extra_vol = extra_env.pop("extra_volumes", None) or []
    if isinstance(extra_vol, list):
        params["extra_volumes"] = [str(v) for v in extra_vol if v]
    # 新卡数决定的 TP（克隆到不同卡数时重写 --tensor-parallel-size）
    raw_tp = extra_env.get("TENSOR_PARALLEL_SIZE")
    try:
        tp_size = int(raw_tp) if raw_tp else None
    except (TypeError, ValueError):
        tp_size = None
    # 其余 extra_env（dict 形式）转 "K=V" 列表塞给模板；
    # 排除模板自己渲染的项（MODEL/PORT 等已在 params 顶层），避免重复
    template_rendered_keys = {"MODEL", "PORT", "TENSOR_PARALLEL_SIZE",
                              "GPU_MEMORY_UTILIZATION", "MAX_MODEL_LEN",
                              "DTYPE", "ENFORCE_EAGER", "VLLM_API_KEY",
                              # 内部透传字段（非真实容器 env）
                              "vllm_command", "is_vllm_serve_style",
                              "source_model_path", "extra_volumes",
                              "VLLM_COMMAND"}
    # vLLM 参数映射：克隆链路把 flag 转成大写 env，但模板 Jinja 变量是小写
    # （{{ gpu_memory_utilization | default('0.9') }} 等）。两条路都断了会
    # 静默回落模板默认值（0.9/32768/auto），hb-serve 系克隆丢失源参数。
    _env_to_param = {
        "GPU_MEMORY_UTILIZATION": "gpu_memory_utilization",
        "MAX_MODEL_LEN": "max_model_len",
        "DTYPE": "dtype",
        "ENFORCE_EAGER": "enforce_eager",
    }
    for env_key, param_key in _env_to_param.items():
        if env_key in extra_env and extra_env[env_key] is not None:
            params[param_key] = extra_env[env_key]
    kv_lines = [
        f"{k}={v}" for k, v in extra_env.items()
        if k not in template_rendered_keys and v is not None
    ]
    if kv_lines:
        params["extra_env_list"] = kv_lines
    if isinstance(vc, list) and vc:
        container_model = f"/workspace/{model_name}"
        src_container_prefix = src_model_path or src_model_host_path
        params["vllm_command"] = _rewrite_vllm_command(
            vc, src_container_prefix, container_model, port, tp_size=tp_size
        )
    if isinstance(iss, bool):
        params["is_vllm_serve_style"] = iss
    elif isinstance(iss, str):
        params["is_vllm_serve_style"] = iss.lower() in ("1", "true", "yes")


def _rewrite_vllm_command(
    tokens: list,
    src_container_prefix: str,
    container_model: str,
    port: int,
    tp_size: int | None = None,
) -> list:
    """重写克隆过来的 vLLM 参数：模型路径对齐新挂载，监听端口用本次分配的端口。

    tp_size 给出时同步重写 --tensor-parallel-size——源 TP=4 克隆到 1/2 卡时
    若保留旧值，vLLM 会在少量卡上起过多 worker 直接失败。
    """
    rewritten = []
    path_flags = {"--model", "--chat-template"}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--port" and index + 1 < len(tokens):
            rewritten.extend(["--port", str(port)])
            index += 2
            continue
        if isinstance(token, str) and token.startswith("--port="):
            rewritten.append(f"--port={port}")
            index += 1
            continue
        if (
            tp_size
            and token in ("--tensor-parallel-size", "--tensor-parallel-size=")
            and index + 1 < len(tokens)
        ):
            rewritten.extend(["--tensor-parallel-size", str(tp_size)])
            index += 2
            continue
        if (
            isinstance(token, str)
            and token.startswith("--tensor-parallel-size=")
            and tp_size
        ):
            rewritten.append(f"--tensor-parallel-size={tp_size}")
            index += 1
            continue
        if (
            isinstance(token, str)
            and token in path_flags
            and index + 1 < len(tokens)
            and isinstance(tokens[index + 1], str)
            and tokens[index + 1].startswith("/")
        ):
            rewritten.append(token)
            rewritten.append(
                _rewrite_container_path(tokens[index + 1], src_container_prefix, container_model)
            )
            index += 2
            continue
        if index == 0 and isinstance(token, str) and token.startswith("/") and not token.startswith("--"):
            rewritten.append(container_model)
            index += 1
            continue
        rewritten.append(token)
        index += 1
    return rewritten


def _rewrite_container_path(
    path: str, src_host_prefix: str, dst_container_prefix: str
) -> str:
    """把源容器内的绝对路径重写为新容器内的等价路径。

    源部署可能把模型挂在 /opt/models/...，但新容器统一挂到 /workspace/<name>。
    重写规则：以 src_host_prefix 开头的路径替换前缀；其他路径保持原样（如 /dev/shm）。
    """
    if not path or not src_host_prefix or not dst_container_prefix:
        return path
    src = src_host_prefix.rstrip("/")
    dst = dst_container_prefix.rstrip("/")
    if not src:
        return path
    if path == src:
        return dst
    if path.startswith(src + "/"):
        return dst + path[len(src):]
    return path


def _render_legacy_yaml(image, gpus, remote_model_path, port, tp_size, consul_host, consul_token, service_name, model_key_path, remote_key_dir, allow_consul, consul_port):
    """Fallback to legacy YAML rendering."""
    return render_deploy_yaml(
        image=image,
        gpus=gpus,
        model_path=remote_model_path,
        port=port,
        tp_size=tp_size,
        consul_host=consul_host if allow_consul else "",
        consul_token=consul_token,
        service_name=service_name,
        key_path=f"{remote_key_dir}" if model_key_path else "",
    )


def run_deployment_async(
    deploy_id: int,
    server_id: int,
    model_id: int,
    image: str,
    port: int,
    gpus: str,
    consul_host: str,
    consul_token: str,
    service_name: str,
    template_name: str = "",
    service_type: str = "chat",
    api_key: str = "",
    protocol: str = "http",
    consul_port: int = 8500,
    allow_consul: bool = False,
    extra_env: dict | None = None,
):
    """异步执行部署 (在后台线程中运行)"""
    set_deploy_progress(deploy_id, "initializing", "正在初始化部署...", 0)

    def _run():
        from database.models import SessionLocal
        from api.server import get_server
        from api.model import get_model
        db_thread = SessionLocal()
        try:
            server = get_server(db_thread, server_id)
            model = get_model(db_thread, model_id)
            if not server:
                set_deploy_progress(deploy_id, "failed", "服务器不存在", 100, "failed")
                # 落库防止 pending 永久卡死（重启后内存进度丢失）
                update_deployment_status(db_thread, deploy_id, "failed")
                return
            if not model:
                set_deploy_progress(deploy_id, "failed", "模型不存在", 100, "failed")
                update_deployment_status(db_thread, deploy_id, "failed")
                return

            _run_deployment_impl(
                db=db_thread,
                deploy_id=deploy_id,
                server=server,
                model=model,
                image=image,
                port=port,
                gpus=gpus,
                consul_host=consul_host,
                consul_token=consul_token,
                service_name=service_name,
                template_name=template_name,
                service_type=service_type,
                api_key=api_key,
                protocol=protocol,
                consul_port=consul_port,
                allow_consul=allow_consul,
                extra_env=extra_env,
            )
        except Exception as e:
            set_deploy_progress(deploy_id, "failed", str(e), 100, "failed")
            try:
                update_deployment_status(db_thread, deploy_id, "failed")
            except Exception as db_exc:
                logger.error("落库失败状态出错 deploy=%s: %s", deploy_id, db_exc)
        finally:
            db_thread.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
