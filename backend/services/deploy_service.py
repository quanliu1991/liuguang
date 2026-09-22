import logging
import os
import shlex
import threading
import uuid
from datetime import datetime
from database.models import Deployment
from services.ssh_service import SSHService
from services.yaml_service import render_deploy_yaml
from services.model_transfer_service import sync_model_rsync, sync_key_files
from services.template_service import get_template_service
from services.curl_generate_service import generate_health_check_url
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


def _search_model_on_server(ssh: SSHService, model_name: str) -> str | None:
    """在目标服务器上搜索模型目录, 按优先级遍历常见路径

    Returns:
        找到的模型绝对路径, 或 None
    """
    for search_dir in REMOTE_MODEL_SEARCH_DIRS:
        cmd = (
            f"find {shlex.quote(search_dir)} -maxdepth {REMOTE_MODEL_FIND_MAXDEPTH} "
            f"-type d -name {shlex.quote(model_name)} 2>/dev/null | head -1"
        )
        exit_code, output, _ = ssh.exec_command(cmd, timeout=60)
        if exit_code == 0:
            found_path = output.strip()
            if found_path:
                logger.info(f"在目标服务器找到模型: {found_path}")
                return found_path
    return None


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
        for gpu_id in gpu_list:
            gpu_id = gpu_id.strip()
            for line in gpu_lines:
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3 and parts[0] == gpu_id:
                    used = int(parts[1].replace(" MiB", ""))
                    if used > 100:
                        raise RuntimeError(f"GPU {gpu_id} 已被占用 (已使用 {used} MiB)")

        # 2. 校验 Port 是否占用
        set_deploy_progress(deploy_id, "check_port", f"正在检查端口 {port} 是否占用...", 15)
        logger.info(f"[部署 {deploy_id}] 步骤2: 校验 Port {port} 是否占用")
        # 精确匹配行尾端口：裸 grep :{port} 会把 8000 误判到 :18000/:80001
        exit_code, output, error = ssh.exec_command(f"ss -tlnp | grep -E ':{int(port)}\\s'")
        if exit_code == 0:
            raise RuntimeError(f"Port {port} 已被占用")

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
        if registered_loc:
            # 检测"目录存在但为空"：曾发现过的空目录（rsync 中断、误登记等）会导致
            # 部署把空目录挂进容器，vLLM 报 chat_template 不存在等难懂错误。
            # 必须看到至少一个 safetensors / bin / pt 文件才算有效模型目录。
            exit_code, _, _ = ssh.exec_command(
                f"test -d {shlex.quote(registered_loc.path)} && "
                f"find {shlex.quote(registered_loc.path)} -maxdepth 1 -name '*.safetensors' -o -name '*.bin' -o -name '*.pt' 2>/dev/null | head -1 | grep -q ."
            )
            if exit_code == 0:
                remote_model_path = registered_loc.path
                logger.info(f"[部署 {deploy_id}] 使用登记路径: {remote_model_path}")
                # 部署成功使用后刷新 last_seen_at
                registered_loc.last_seen_at = datetime.utcnow()
                registered_loc.verified = 1
                db.commit()
            else:
                logger.warning(
                    f"[部署 {deploy_id}] 登记路径 {registered_loc.path} 不存在或为空目录, 改为搜索"
                )
                # 标记 verified=0：下次扫描会重新核实，避免持续引用一个空目录
                if registered_loc.verified:
                    registered_loc.verified = 0
                    db.commit()

        if not remote_model_path:
            remote_model_path = _search_model_on_server(ssh, model.name)
            if remote_model_path:
                # 命中即登记（统一走 upsert_location，避免与手动登记产生重复行）
                from services.model_location_service import upsert_location
                upsert_location(
                    db,
                    model_id=model.id,
                    server_id=server.id,
                    path=remote_model_path,
                    source="discovered",
                    verified=True,
                )

        remote_key_dir = f"{REMOTE_KEY_DIR}/{model.name}"

        if remote_model_path:
            set_deploy_progress(deploy_id, "check_model_done", f"模型已存在: {remote_model_path}", 30)
            logger.info(f"[部署 {deploy_id}] 目标服务器已有模型: {remote_model_path}")
        else:
            logger.info(f"[部署 {deploy_id}] 模型未找到, 开始同步到 {REMOTE_MODEL_DIR}")
            if not os.path.exists(model.path):
                raise RuntimeError(f"本地模型路径不存在: {model.path}")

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
            if template_name:
                tpl = ts.get_template(template_name)
                if tpl:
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
                        # vLLM 启动方式适配：克隆/方案部署时优先用源部署的真实启动参数；
                        # 普通新建部署走模板默认（旧版 python3 -m 写法 / vllm serve 写法）
                        "vllm_command": [],
                        "is_vllm_serve_style": False,
                        # 额外挂载 / 额外环境变量（来自源部署 yaml_content 解析；
                        # 普通新建部署为空，模板 {% if %} 跳过）
                        "extra_volumes": [],
                        "extra_env_list": [],
                    }
                    # extra_env 中带 vllm_command / is_vllm_serve_style / source_model_path 等时优先使用
                    # （来自 prepare_clone_deployment / prepare_deploy_from_snapshot 组装的 payload）
                    if extra_env and isinstance(extra_env, dict):
                        vc = extra_env.pop("vllm_command", None) or extra_env.get("VLLM_COMMAND")
                        iss = extra_env.pop("is_vllm_serve_style", None)
                        # 源部署的模型宿主路径前缀（容器内可能挂到 /opt/models/...），
                        # 用于把 --chat-template 等子路径重写为新容器内 /workspace/<name> 路径
                        src_model_path = extra_env.pop("source_model_path", None) or ""
                        extra_vol = extra_env.pop("extra_volumes", None) or []
                        if isinstance(extra_vol, list):
                            params["extra_volumes"] = [str(v) for v in extra_vol if v]
                        # 其余 extra_env（dict 形式）转 "K=V" 列表塞给模板；
                        # 排除模板自己渲染的项（MODEL/PORT 等已在 params 顶层），避免重复
                        template_rendered_keys = {"MODEL", "PORT", "TENSOR_PARALLEL_SIZE",
                                                  "GPU_MEMORY_UTILIZATION", "MAX_MODEL_LEN",
                                                  "DTYPE", "ENFORCE_EAGER", "VLLM_API_KEY",
                                                  # 内部透传字段（非真实容器 env）
                                                  "vllm_command", "is_vllm_serve_style",
                                                  "source_model_path", "extra_volumes",
                                                  "VLLM_COMMAND"}
                        kv_lines = [
                            f"{k}={v}" for k, v in extra_env.items()
                            if k not in template_rendered_keys and v is not None
                        ]
                        if kv_lines:
                            params["extra_env_list"] = kv_lines
                        if isinstance(vc, list) and vc:
                            # 把源容器内的绝对路径重写为新容器内的等价路径。
                            # 涉及：vllm serve 第一个位置参数（模型路径）、--model 值、
                            #      --chat-template 等路径型 flag 值
                            container_model = f"/workspace/{model_name_for_render}"
                            # 源容器内路径 = 源宿主路径（vllm 镜像通常直接挂宿主路径，无 /workspace 重映射）
                            src_container_prefix = src_model_path or remote_model_path
                            rewritten = []
                            i = 0
                            _PATH_FLAGS = {"--model", "--chat-template"}
                            while i < len(vc):
                                tok = vc[i]
                                if (
                                    isinstance(tok, str)
                                    and tok in _PATH_FLAGS
                                    and i + 1 < len(vc)
                                    and isinstance(vc[i + 1], str)
                                    and vc[i + 1].startswith("/")
                                ):
                                    rewritten.append(tok)
                                    rewritten.append(
                                        _rewrite_container_path(
                                            vc[i + 1], src_container_prefix, container_model
                                        )
                                    )
                                    i += 2
                                    continue
                                # vllm serve 风格：第一个位置参数是模型路径
                                if i == 0 and isinstance(tok, str) and tok.startswith("/") and not tok.startswith("--"):
                                    rewritten.append(container_model)
                                    i += 1
                                    continue
                                rewritten.append(tok)
                                i += 1
                            params["vllm_command"] = rewritten
                        if isinstance(iss, bool):
                            params["is_vllm_serve_style"] = iss
                        elif isinstance(iss, str):
                            params["is_vllm_serve_style"] = iss.lower() in ("1", "true", "yes")
                    if extra_env:
                        params.update(extra_env)

                    errors = ts.validate_params(template_name, params)
                    if errors:
                        raise ValueError(f"模板参数校验失败: {'; '.join(errors)}")
                    yaml_content = ts.render_template(template_name, params)
                else:
                    yaml_content = _render_legacy_yaml(
                        image, gpus, remote_model_path, port, tp_size,
                        consul_host, consul_token, service_name, model.key_path,
                        remote_key_dir, allow_consul, consul_port,
                    )
            else:
                yaml_content = _render_legacy_yaml(
                    image, gpus, remote_model_path, port, tp_size,
                    consul_host, consul_token, service_name, model.key_path,
                    remote_key_dir, allow_consul, consul_port,
                )
        except ValueError:
            raise
        except Exception:
            yaml_content = _render_legacy_yaml(
                image, gpus, remote_model_path, port, tp_size,
                consul_host, consul_token, service_name, model.key_path,
                remote_key_dir, allow_consul, consul_port,
            )

        # 5. 上传 YAML
        set_deploy_progress(deploy_id, "upload_yaml", "正在上传配置文件...", 85)
        logger.info(f"[部署 {deploy_id}] 步骤5: 上传 YAML 到远程服务器")
        ssh.upload_content(yaml_content, REMOTE_YAML_PATH)

        # 6. 执行 das-start
        set_deploy_progress(deploy_id, "start_service", "正在启动服务...", 90)
        logger.info(f"[部署 {deploy_id}] 步骤6: 执行 das-start")
        exit_code, output, error = ssh.exec_command(
            f"das-start start {REMOTE_YAML_PATH}", timeout=300
        )
        if exit_code != 0:
            # das-start 常把原因打在 stdout，stderr 为空时进度里只剩「执行失败:」
            detail = (error or output or "").strip() or f"exit_code={exit_code}"
            detail = detail[-800:]
            logger.error("[部署 %s] das-start 失败 exit=%s: %s", deploy_id, exit_code, detail)
            set_deploy_progress(deploy_id, "failed", f"das-start 执行失败: {detail}", 100, "failed")
            update_deployment_status(db, deploy_id, "failed", yaml_content)
            raise RuntimeError(f"das-start 执行失败: {detail}")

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

        # 8. 更新状态
        set_deploy_progress(deploy_id, "done", "部署成功!", 100, "done")
        update_deployment_status(db, deploy_id, "running", yaml_content)
        db.commit()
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
        raise
    finally:
        if ssh:
            ssh.close()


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
