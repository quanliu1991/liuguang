import json
import logging
import os
import re
import shlex
from sqlalchemy import or_
from sqlalchemy.orm import Session
from database.models import Deployment, Model
from services.deployment_snapshot_service import save_snapshot
from services.ssh_service import SSHService
from services.ssh_circuit_breaker import (
    SSHCircuitOpen,
    circuit_breaker,
    guard_background_ssh,
)
from services.digital_twin_service import _mark_server_ssh_result

logger = logging.getLogger(__name__)

REMOTE_MODEL_DIR = "/opt/models"

MODEL_PATH_PATTERNS = [
    f"{REMOTE_MODEL_DIR}/",
    "/workspace/",
]


def scan_server_containers(db: Session, server) -> dict:
    """
    通过 GPU PID 扫描服务器上的模型服务, 补录到部署表

    流程:
    1. nvidia-smi 获取所有使用 GPU 的进程 (PID + GPU ID + 显存)
    2. 通过 PID 查找所属容器
    3. docker inspect 获取容器完整配置
    4. 解析启动命令/脚本提取端口、模型路径等
    5. 匹配模型并创建/同步部署记录
    6. 清理该服务器上已不存在容器的所有部署记录

    Returns: {"scanned": N, "added": M, "synced": K, "skipped": P, "removed": R, "errors": [...]}
    """
    result = {"scanned": 0, "added": 0, "synced": 0, "skipped": 0, "removed": 0, "errors": []}

    # 不再硬性要求 server.ssh_key——SSHService 在 key_content/key_path 均为空时
    # 会自动走 paramiko 默认认证链（ssh-agent / ~/.ssh/id_rsa 等）。
    # 入口先尝试连接，连不上再标记错误，避免误杀走 ssh-agent 的服务器。
    ssh = None
    try:
        # R2 熔断：后台扫描在退避窗口内快速失败
        guard_background_ssh(server.ip)
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key or None,
            port=server.ssh_port or 22,
        )
        _mark_server_ssh_result(db, server.id, success=True)

        # Step 1: Get GPU processes via nvidia-smi
        gpu_processes = ssh.get_gpu_processes()
        if gpu_processes is None:
            logger.warning(
                f"扫描服务器 {server.name} nvidia-smi 失败，跳过本轮补录与清理"
            )
            result["errors"].append(f"扫描服务器 {server.name} nvidia-smi 失败，已跳过清理")
            return result
        logger.info(f"扫描服务器 {server.name} ({server.ip}), 发现 {len(gpu_processes)} 个 GPU 进程")

        # Group processes by PID (a PID may use multiple GPUs)
        pid_map = {}
        for proc in gpu_processes:
            pid = proc["pid"]
            if pid not in pid_map:
                pid_map[pid] = {
                    "gpu_ids": [],
                    "total_gpu_mem_mi": 0,
                }
            pid_map[pid]["gpu_ids"].append(proc["gpu_id"])
            pid_map[pid]["total_gpu_mem_mi"] += proc["gpu_mem_mi"]

        # Get nvidia-smi output to calculate GPU memory utilization
        nvidia_output, _ = _get_nvidia_smi_full(ssh)

        # Map PID to container info, then aggregate GPU data per container
        container_info_map = {}  # container_name -> {"gpu_ids": set, "total_gpu_mem_mi": int, "runtime": str, "container_id": str}
        skipped_pids = 0
        for pid, pid_info in pid_map.items():
            container_info = ssh.get_pid_container_info(pid)
            if not container_info:
                logger.debug(f"PID {pid} 未找到所属容器, 跳过")
                skipped_pids += 1
                continue
            name = container_info["name"]
            if name not in container_info_map:
                container_info_map[name] = {
                    "gpu_ids": set(),
                    "total_gpu_mem_mi": 0,
                    "runtime": container_info.get("runtime", "unknown"),
                    "container_id": container_info.get("container_id", ""),
                }
            for gid in pid_info["gpu_ids"]:
                container_info_map[name]["gpu_ids"].add(gid)
            container_info_map[name]["total_gpu_mem_mi"] += pid_info["total_gpu_mem_mi"]

        # Track all found container names for this server
        found_container_names = set()

        # Process each container with aggregated GPU info
        result["skipped"] += skipped_pids
        for container_name, agg_info in container_info_map.items():
            found_container_names.add(container_name)
            result["scanned"] += 1

            try:
                # Inspect container based on runtime type
                if agg_info.get("runtime") == "containerd":
                    # K8s containerd - use crictl to inspect
                    container_info = ssh.inspect_k8s_container(agg_info["container_id"])
                    if not container_info:
                        logger.warning(f"无法检查 K8s 容器 {container_name}, 跳过")
                        result["skipped"] += 1
                        continue
                else:
                    # Docker container
                    container_info = ssh.inspect_container(container_name)
                    if not container_info:
                        logger.warning(f"无法检查容器 {container_name}, 跳过")
                        result["skipped"] += 1
                        continue

                # Enrich container info with aggregated GPU data from all PIDs
                container_info["gpu_ids"] = sorted(agg_info["gpu_ids"])
                container_info["total_gpu_mem_mi"] = agg_info["total_gpu_mem_mi"]

                # Extract port and model info from startup command/script
                startup_info = _extract_from_startup(ssh, container_info)
                container_info["port"] = container_info.get("port") or startup_info.get("port")
                # 启动命令提取的 model_path 是容器内视角（/workspace/...），
                # 通过 mounts 反查替换前缀还原宿主路径。
                # 注意：启动命令（vllm serve 位置参数 / --model 标志 / PORT 环境变量）
                # 是用户明确指定的模型，优先级高于挂载目录探测——挂载可能是父目录
                # (/data/models 含多个模型)，探测会取错。
                startup_model_path = _map_to_host_path(
                    startup_info.get("model_path"), container_info.get("mounts") or []
                )
                if startup_model_path:
                    container_info["model_path"] = startup_model_path
                # 否则保留 inspect_container 从挂载还原的 model_path
                container_info["model_name"] = startup_info.get("model_name")

                if startup_info.get("served_env_line"):
                    env_lines = list(container_info.get("env") or [])
                    sl = startup_info["served_env_line"]
                    if sl not in env_lines:
                        env_lines.append(sl)
                    container_info["env"] = env_lines

                # 过滤非服务容器（vLLM BI 测试 / 基准脚本 / 训练任务等）。
                # 这些容器有 GPU 进程但不是模型服务：CMD 是 .py 脚本且非推理入口
                # （典型特征：/tests/test_*.py、bench_*.py、eval_*.py 等），
                # 也没有对外端口（published_ports 空 / PORT env 缺失）。
                # 误登记会让部署列表出现 upbeat_lamport 这类 Docker 随机命名的"假部署"。
                if _is_non_service_container(container_info):
                    logger.info(
                        f"跳过非服务容器 {container_name}: "
                        f"启动命令为测试/基准脚本 (cmd={container_info.get('command') or []})"
                    )
                    result["skipped"] += 1
                    continue

                # Step 4: Check if deployment record already exists (by server_id + service_name)
                existing = db.query(Deployment).filter(
                    Deployment.service_name == container_name,
                    Deployment.server_id == server.id,
                ).first()

                if existing:
                    _sync_deployment_status(db, existing, container_info, server)
                    result["synced"] += 1
                    logger.info(f"同步部署记录: {container_name} -> {container_info['status']}")
                else:
                    model_id = _try_auto_match_model(db, server.id, container_info)
                    if model_id is not None:
                        _create_deployment_from_container(
                            db, server, container_info, model_id
                        )
                        result["added"] += 1
                        logger.info(f"自动补录部署: {container_name} (model_id={model_id})")
                    else:
                        result["skipped"] += 1
                        model_path_info = container_info.get("model_path", "") or container_info.get("model_name", "")
                        logger.info(
                            f"跳过容器 {container_name}: 无法匹配模型 "
                            f"(模型路径: {model_path_info})"
                        )
            except Exception as e:
                result["errors"].append(f"处理容器 {container_name} 时出错: {str(e)}")
                logger.error(f"处理容器 {container_name} 时出错: {str(e)}")

        # Step 5: 残留部署自动清理（保持服务列表与真实 Running 容器一致）
        #
        # 旧版过滤 from_source=='scan'，实际写入 'scanned'，清理器从未工作。
        # 现对全部非 pending 部署：docker inspect 确认已退出/不存在 → 立刻
        # 落库方案并删除，列表不再留 stopped 残留行。
        clean_result = _cleanup_missing_deployments(
            db, server, found_container_names, ssh=ssh,
        )
        result["removed"] += clean_result["removed"]
        result["marked_stopped"] = clean_result.get("marked_stopped", 0)

    except Exception as e:
        logger.error(f"扫描服务器 {server.name} 失败: {str(e)}")
        if not isinstance(e, SSHCircuitOpen):
            circuit_breaker.record_failure(server.ip)
            _mark_server_ssh_result(db, server.id, success=False)
        result["errors"].append(f"扫描服务器 {server.name} 失败: {str(e)}")
    finally:
        if ssh:
            ssh.close()

    return result


def _cleanup_missing_deployments(
    db: Session,
    server,
    found_container_names: set[str],
    ssh=None,
) -> dict[str, int]:
    """清理残留部署，使列表与真实 Running 容器一致。

    确认已死（不在 GPU 进程列表，且 docker inspect 不是 Running / 容器已不存在）
    → 立刻自动落库方案并删除记录，不再在列表里留 stopped 行。

    inspect 抛异常（SSH 抖动）→ 本轮跳过该条，避免误删。
    nvidia-smi 失败时调用方不会走进这里。

    阈值 LIUGUANG_AUTOCLEAN_MISSING_THRESHOLD 默认 2（标 stopped 后再等一个周期确认）。
    设为 1 可改回「确认即删」；3+ 更保守。
    LIUGUANG_SNAPSHOT_ON_DELETE=0 关闭删除前落库。

    返回 {"removed": N, "marked_stopped": N}
    """
    threshold = int(os.environ.get("LIUGUANG_AUTOCLEAN_MISSING_THRESHOLD", "2"))
    auto_snapshot = os.environ.get("LIUGUANG_SNAPSHOT_ON_DELETE", "1") != "0"

    out = {"removed": 0, "marked_stopped": 0}

    all_deploys = db.query(Deployment).filter(
        Deployment.server_id == server.id,
        Deployment.status != "pending",
    ).all()

    def _containerd_alive(service_name: str) -> bool:
        """crictl 再确认：containerd/K8s 容器不在 docker ps 里，docker inspect
        会误判为已死；用 crictl ps --name 确认（无 crictl 的环境命令失败返回 False）。
        """
        if ssh is None:
            return False
        try:
            exit_code, cout, _ = ssh.exec_command(
                f"crictl ps --state Running --name {shlex.quote(service_name)} -q 2>/dev/null | head -1",
                timeout=15,
            )
            return exit_code == 0 and bool(cout.strip())
        except Exception:
            return False

    for dep in all_deploys:
        alive = dep.service_name in found_container_names
        inspect_uncertain = False
        if not alive and ssh is not None:
            try:
                info = ssh.inspect_container(dep.service_name)
                if info and info.get("running"):
                    alive = True
            except Exception as inspect_exc:
                inspect_uncertain = True
                logger.warning(
                    f"[autoclean] inspect {dep.service_name} 失败，本轮跳过: {inspect_exc}"
                )

        if not alive and not inspect_uncertain and _containerd_alive(dep.service_name):
            alive = True

        if alive:
            if (dep.missing_count or 0) > 0:
                dep.missing_count = 0
            continue

        if inspect_uncertain:
            continue

        if dep.status != "stopped":
            dep.status = "stopped"
            out["marked_stopped"] += 1
            logger.info(
                f"[autoclean] 部署 {dep.service_name} (#{dep.id}, from={dep.from_source}) "
                f"容器不存在或已退出 → status=stopped"
            )
        dep.missing_count = (dep.missing_count or 0) + 1

        if dep.missing_count >= threshold:
            if auto_snapshot:
                try:
                    snap = save_snapshot(db, dep)
                    logger.info(
                        f"[autoclean] 部署 {dep.service_name} 自动落库为方案 #{snap.id}"
                    )
                except Exception as snap_exc:
                    logger.warning(
                        f"[autoclean] 自动落库方案失败 {dep.service_name}: {snap_exc}"
                    )
            logger.info(
                f"[autoclean] 清理残留部署 {dep.service_name} (#{dep.id}, "
                f"missing={dep.missing_count}, from={dep.from_source})"
            )
            _fail_running_agent_actions_for_deploy(
                db,
                dep.id,
                f"部署 {dep.service_name} (#{dep.id}) 已被自动清理，容器不在或已退出。",
            )
            db.delete(dep)
            out["removed"] += 1

    db.commit()
    return out


def _fail_running_agent_actions_for_deploy(db: Session, deploy_id: int, error: str) -> None:
    """部署记录被删掉时，把还在 running 的智能体动作收成 failed。"""
    try:
        from database.models import AgentAction
        from api.agent import append_event, mark_action_status, to_action_response
    except Exception:
        return
    actions = (
        db.query(AgentAction)
        .filter(AgentAction.deployment_id == deploy_id, AgentAction.status == "running")
        .all()
    )
    for action in actions:
        try:
            updated = mark_action_status(db, action.id, "failed", error=error)
            append_event(db, action.conversation_id, "action.status", to_action_response(updated))
        except Exception as exc:
            logger.warning(
                "[autoclean] 收尾智能体动作失败 action=%s deploy=%s: %s",
                action.id,
                deploy_id,
                exc,
            )


def _get_nvidia_smi_full(ssh):
    """获取完整的 nvidia-smi 输出用于解析 GPU 总显存"""
    try:
        cmd = "nvidia-smi --query-gpu=index,memory.total,memory.used --format=csv,noheader,nounits"
        exit_code, output, error = ssh.exec_command(cmd)
        gpu_info = {}
        for line in output.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                gpu_info[int(parts[0])] = {
                    "total_mi": int(parts[1]),
                    "used_mi": int(parts[2]),
                }
        return gpu_info, exit_code == 0
    except Exception:
        return {}, False


def _map_to_host_path(container_path: str, mounts: list) -> str:
    """把容器内路径（/workspace/...）映射回宿主机路径。

    遍历 Mounts，若容器路径以某 Destination 为前缀，则用对应 Source 替换前缀。
    没有匹配的挂载或非绝对路径时原样返回。
    """
    if not container_path or not container_path.startswith("/"):
        return container_path or ""
    for mount in mounts or []:
        dest = (mount.get("Destination") or "").rstrip("/")
        src = (mount.get("Source") or "").rstrip("/")
        if not dest or not src:
            continue
        if container_path == dest or container_path.startswith(dest + "/"):
            return src + container_path[len(dest):]
    return container_path


# 测试 / 基准 / 评测脚本常见命名前缀（CMD 是这些前缀的 .py 文件 → 不是模型服务）
_NON_SERVICE_SCRIPT_PREFIXES = (
    "test_",
    "tests/",
    "bench",
    "eval_",
    "evals/",
    "run_benchmark",
    "profile_",
    "tune_",
)


def _is_non_service_container(container_info: dict) -> bool:
    """判断容器是否是非服务型（测试 / 基准脚本等），不应登记为部署。

    判定（满足所有条件）：
    1. 启动命令是 .py 脚本（entrypoint 或 CMD 第一项以 .py 结尾）
    2. 脚本名命中测试/基准/评测前缀（test_/bench/eval_/profile_/tune_ 等）
    3. 没有对外端口（published_ports 为空且 PORT env 缺失）

    同时排除已知推理入口：vllm / api_server / openai / serve / sagemaker 等。
    """
    entrypoint = [str(t) for t in (container_info.get("entrypoint") or [])]
    command = [str(t) for t in (container_info.get("command") or [])]
    args = entrypoint + command
    if not args:
        return False

    # 找出第一个可执行 token（跳过 python/python3/-m 等解释器）
    script_tok = ""
    for tok in args:
        base = tok.rsplit("/", 1)[-1]
        if base in ("python", "python3", "python3.10", "python3.11", "python3.12",
                    "-m", "bash", "sh", "env"):
            continue
        script_tok = base
        break
    if not script_tok or not script_tok.endswith(".py"):
        return False

    # 已知推理入口（vllm / OpenAI / sagemaker 等）— 即使是 .py 也是服务
    script_lower = script_tok.lower()
    if any(k in script_lower for k in ("vllm", "api_server", "openai", "sagemaker", "serve")):
        return False

    # 命中测试/基准/评测前缀
    if not any(script_lower.startswith(p) for p in _NON_SERVICE_SCRIPT_PREFIXES):
        return False

    # 没有对外端口才是"纯跑任务"容器；如果有端口说明可能同时起了 API
    published = container_info.get("published_ports") or {}
    port = container_info.get("port")
    if published or port:
        return False

    return True


def _extract_from_startup(ssh, container_info):
    """
    从容器的启动命令或启动脚本中提取部署信息

    提取:
    - port: 服务端口
    - model_path: 模型路径
    - model_name: 模型名称 (从路径中提取)
    """
    result = {"port": None, "model_path": None, "model_name": None}
    env = container_info.get("env", [])
    entrypoint = container_info.get("entrypoint") or []
    command = container_info.get("command", [])

    # Convert env list to dict for easy lookup
    env_dict = {}
    for e in env:
        if "=" in e:
            k, v = e.split("=", 1)
            env_dict[k] = v

    # Extract PORT from environment variables
    for key in ["PORT", "port", "server_port", "api_port", "http_port"]:
        if key in env_dict:
            try:
                result["port"] = int(env_dict[key])
                break
            except (ValueError, TypeError):
                pass

    # Extract MODEL path from environment variables
    for key in ["MODEL", "model_path", "MODEL_PATH", "model_dir", "MODEL_DIR"]:
        if key in env_dict:
            result["model_path"] = env_dict[key]
            break

    # vLLM 新版镜像（v0.6+）：ENTRYPOINT=["vllm","serve"]，CMD 第一个位置参数是模型路径。
    # 旧版：ENTRYPOINT=[nvidia_entrypoint.sh]，CMD=[python3,-m,vllm...,--model,<path>]。
    # 用与 parse_clone_spec 相同的判定方式，避免把 "vllm serve" 当 flag 读。
    is_vllm_serve_style = (
        "vllm" in entrypoint
        and (entrypoint[-1:] == ["serve"] or "serve" in entrypoint)
    )
    vllm_args = command if is_vllm_serve_style else list(entrypoint) + list(command)

    if command or entrypoint:
        cmd_str = " ".join(vllm_args) if vllm_args else ""
        # Check if it's a script path（精确 token 匹配，不能用 "in" 字符串包含
        # —— 否则 "nvidia_entrypoint.sh" 等含 sh 字符的 entrypoint 会误命中）
        # NVIDIA CUDA 镜像的官方 entrypoint 包装脚本，不是用户启动脚本，跳过
        skip_entrypoint_wrappers = {
            "nvidia_entrypoint.sh",
            "/nvidia_entrypoint.sh",
            "/usr/bin/nvidia_entrypoint.sh",
            "/docker-entrypoint.sh",
            "entrypoint.sh",
        }
        tokens = cmd_str.split()
        script_content = None
        for tk in tokens:
            if tk == "bash" or tk == "sh":
                continue
            if tk in skip_entrypoint_wrappers:
                continue
            if tk.endswith(".sh") or tk.endswith(".py"):
                script_path = tk
                if not script_path.startswith("/"):
                    script_path = "/workspace/" + script_path
                script_content = ssh.read_remote_file(script_path)
                break

        # CMD 直接是 vllm/推理服务启动命令（如 python -m vllm... --model /path --port 8000）
        # 不经过脚本，直接在 cmd_str 上正则提取
        if script_content is None:
            # vllm serve 风格：第一个位置参数（绝对路径，不以 -- 开头）就是模型路径
            if is_vllm_serve_style and vllm_args:
                for tok in vllm_args:
                    if isinstance(tok, str) and tok.startswith("/") and not tok.startswith("--"):
                        if not result["model_path"]:
                            result["model_path"] = tok
                        break
            port_match_cmd = re.search(r'--port[= ](\d+)', cmd_str)
            if port_match_cmd and not result["port"]:
                result["port"] = int(port_match_cmd.group(1))
            model_match_cmd = re.search(
                r'--model(?:_path|-dir)?[= ]["\']?([^\s"\']+)["\']?', cmd_str
            )
            if model_match_cmd and not result["model_path"]:
                result["model_path"] = model_match_cmd.group(1).strip()
            sm_cmd = re.search(r'--served-model-name[= ](\S+)', cmd_str)
            if sm_cmd:
                result["served_env_line"] = f"SERVED_MODEL_NAME={sm_cmd.group(1)}"
    else:
        script_content = None

    if script_content:
        # Extract PORT from script
        port_match = re.search(r'PORT\s*=\s*["\']?(\d+)["\']?', script_content)
        if port_match:
            result["port"] = int(port_match.group(1))

        # Also check for --port argument
        port_match2 = re.search(r'--port\s+(\d+)', script_content)
        if port_match2:
            result["port"] = int(port_match2.group(1))

        # Extract model path from script
        model_match = re.search(r'MODEL\s*=\s*["\']?([^"\n\']+)["\']?', script_content)
        if model_match:
            result["model_path"] = model_match.group(1).strip()

        model_match2 = re.search(r'--model(?:_path|-dir)?\s+["\']?([^"\s\']+)["\']?', script_content)
        if model_match2:
            result["model_path"] = model_match2.group(1).strip()

        if not result.get("served_env_line"):
            sm = re.search(r"--served-model(?:=|\s+)(\S+)", script_content)
            if sm:
                result["served_env_line"] = f"SERVED_MODEL_NAME={sm.group(1)}"

    # Extract model name from model path
    if result["model_path"]:
        result["model_name"] = result["model_path"].rstrip("/").split("/")[-1]

    for sk in ("SERVED_MODEL_NAMES", "SERVED_MODEL_NAME", "SERVED_MODEL", "OPENAI_SERVED_MODEL_NAMES"):
        if env_dict.get(sk, "").strip():
            result["served_env_line"] = f"{sk}={env_dict[sk]}"
            break

    return result


def _sync_deployment_status(db: Session, deployment: Deployment, container_info: dict, server):
    """同步部署状态到实际容器状态。

    服务器上容器若被外部重建/换参数（docker rm + run 新版本、改端口、换镜像），
    这里把 Deployment 表的关键列对齐到最新 inspect 结果：
    - status / gpus / detected_model_name / model_id（原有）
    - image / port（之前从不更新，部署列表显示的还是老值）
    - yaml_content 整段覆盖（含 argv/env/mounts，给方案库 / get_logs 用）
    """
    container_status = container_info.get("status", "unknown")
    if container_status == "running":
        if deployment.status != "running":
            deployment.status = "running"
    elif container_status in ("exited", "dead"):
        if deployment.status == "running":
            deployment.status = "failed"

    # 同步镜像：容器换 tag / 换仓库时表里也是新值
    new_image = (container_info.get("image") or "").strip()
    if new_image and deployment.image != new_image:
        deployment.image = new_image

    # 同步端口：优先 docker inspect 推断的对外端口，其次 argv/env 的 --port / PORT
    new_port = _extract_effective_port(container_info)
    if new_port and deployment.port != new_port:
        deployment.port = new_port

    # Update GPU IDs from actual nvidia-smi data
    gpu_ids = container_info.get("gpu_ids", [])
    if gpu_ids:
        gpu_str = ",".join(str(g) for g in gpu_ids)
        if deployment.gpus != gpu_str:
            deployment.gpus = gpu_str

    # Update detected_model_name — prefer model_name from startup env, fall back to host mount path
    generic_names = {"llm_models", "models", "model", "data", "workspace", "home", "opt"}
    detected = ""
    # Strategy 1: model_name from startup (env MODEL variable)
    if container_info.get("model_name"):
        detected = container_info["model_name"]
    # Strategy 2: model_name_from_host (skip generic names)
    elif container_info.get("model_name_from_host"):
        host_name = container_info["model_name_from_host"]
        if host_name.lower() not in generic_names:
            detected = host_name

    if detected and deployment.detected_model_name != detected:
        registered_model = db.query(Model).filter(
            or_(
                Model.name == detected,
                Model.path.endswith(f"/{detected}"),
            )
        ).first()
        if registered_model:
            deployment.detected_model_name = detected
            if deployment.model_id != registered_model.id:
                deployment.model_id = registered_model.id

    # 运行时元数据（served-model / api_key / 协议 / 端口映射）从容器真实状态刷新。
    # 注意：之前调用的 apply_runtime_from_container_info 不存在（ImportError 被
    # except 静默吞掉，导致这些字段从未同步）。现在用真实存在的
    # fetch_runtime_inference_meta——但它每次会新开 SSH，扫描周期内全量跑太贵，
    # 这里只对状态/端口/镜像实际变化的部署触发（必须放在 yaml_content 覆盖
    # 之前，否则旧 fingerprint 已被新值覆盖、判断永远 false）。
    _maybe_refresh_runtime_meta(db, deployment, server, container_info)

    deployment.yaml_content = json.dumps(container_info, indent=2, ensure_ascii=False)

    # 已存在部署的镜像若未登记，也补一份（覆盖部署后换镜像的场景）
    _register_image_version(db, container_info.get("image", ""), server.id)

    db.commit()


def _try_auto_match_model(db: Session, server_id: int, container_info: dict) -> int | None:
    """
    尝试从容器挂载路径自动匹配模型；未匹配但有完整路径时自动登记。

    匹配策略 (按优先级):
    1. 优先使用从启动命令/脚本中提取的 model_name (最可靠, 来自 env MODEL 变量)
    2. 使用从宿主机挂载路径提取的 model_name_from_host (仅当不是通用目录名时)
    3. 从 Mounts Destination 路径中提取
    4. 从 model_path 中提取最后一段目录名作为兜底
    5. 如果 model_path 包含已注册模型的路径关键词，也尝试匹配
    6. 仍未匹配且有完整路径 → 自动登记 Model + ModelLocation
    """
    model_path = container_info.get("model_path", "")

    # Strategy 1: Use extracted model name from startup env/command (most reliable)
    model_name = container_info.get("model_name")

    # Strategy 2: Use model name from host mount path (skip generic names)
    generic_names = {"llm_models", "models", "model", "data", "workspace", "home", "opt"}
    if not model_name and container_info.get("model_name_from_host"):
        host_name = container_info["model_name_from_host"]
        if host_name.lower() not in generic_names:
            model_name = host_name

    # Strategy 3: Check mounts destination path
    if not model_name:
        mounts = container_info.get("mounts", [])
        for mount in mounts:
            dest = mount.get("Destination", "")
            for pattern in MODEL_PATH_PATTERNS:
                if dest.startswith(pattern):
                    candidate = dest.replace(pattern, "").split("/")[0]
                    if candidate.lower() not in generic_names:
                        model_name = candidate
                    break
            if model_name:
                break

    # Strategy 4: Fallback — extract model name from model_path directly
    if not model_name and model_path:
        model_name = model_path.rstrip("/").split("/")[-1]

    if not model_name:
        return None

    # Query models table for matching model
    model = db.query(Model).filter(
        or_(
            Model.name == model_name,
            Model.path.endswith(f"/{model_name}"),
        )
    ).first()

    # Strategy 5: If no exact match, try matching model_path against all registered models
    if not model and model_path:
        all_models = db.query(Model).all()
        for m in all_models:
            if m.name and m.name in model_path:
                model = m
                break
            # Check if the registered model path (directory name) is a substring of model_path
            if m.path:
                path_dir = m.path.rstrip("/").split("/")[-1]
                if path_dir and path_dir in model_path:
                    model = m
                    break

    if model:
        return model.id

    # Strategy 6: 仍未匹配且知道完整模型路径 → 自动登记 Model + ModelLocation
    # 容器在跑就说明模型实际存在；登记后才能创建部署（Deployment.model_id 不可空）
    if model_path:
        return _auto_register_model(db, server_id, model_path)

    return None


def _auto_register_model(db: Session, server_id: int, model_path: str) -> int | None:
    """扫描时自动登记未注册的模型（写 Models + ModelLocation），返回新 model_id。

    - 模型名取路径最后一段（与 Strategy 4 兜底一致）
    - ModelLocation 落 server_id + 实际路径，source='scan'
    - 同 (model_id, server_id) 已有 location 时复用，不重复
    - 失败（重名冲突 / DB 异常）返回 None，调用方跳过该容器
    """
    from services.model_location_service import upsert_location, sync_model_path

    model_name = model_path.rstrip("/").split("/")[-1]
    if not model_name or model_name.lower() in {"models", "model", "hf", "weights", "ckpt"}:
        return None

    # 重名冲突时附加路径短哈希避免 UNIQUE(name) 失败
    candidate = model_name
    existing = db.query(Model).filter(Model.name == candidate).first()
    if existing:
        return None  # 同名模型已存在却没匹配上 → 说明不是同一个，跳过避免覆盖

    try:
        model = Model(
            name=candidate,
            path=model_path,
            gpu_required=1,  # 后续 gpu-estimates 实测后自动重算
        )
        db.add(model)
        db.flush()
        upsert_location(
            db,
            model_id=model.id,
            server_id=server_id,
            path=model_path,
            source="scan",
            verified=True,
        )
        sync_model_path(db, model.id)
        db.commit()
        db.refresh(model)
        logger.info(f"扫描自动登记模型: {candidate} -> {model_path} (server_id={server_id})")
        return model.id
    except Exception as exc:
        db.rollback()
        logger.warning(f"自动登记模型失败 {model_name}: {exc}")
        return None


def _extract_effective_port(container_info: dict) -> int | None:
    """从容器 inspect 推断对外端口（host 网络模式直接用监听端口）。

    优先级：
    1. inspect 推断的 effective_host_port（已考虑 bridge 端口映射）
    2. argv 中的 --port / --port=NNNN
    3. env 中的 PORT
    4. internal_listen_port（host 网络下等于对外端口）
    """
    try:
        ehp = container_info.get("effective_host_port")
        if ehp is not None:
            return int(ehp)

        argv = container_info.get("argv") or []
        for i, tok in enumerate(argv):
            if not isinstance(tok, str):
                continue
            if tok == "--port" and i + 1 < len(argv) and str(argv[i + 1]).isdigit():
                return int(argv[i + 1])
            if tok.startswith("--port=") and tok[7:].isdigit():
                return int(tok[7:])

        env_list = container_info.get("env") or []
        for e in env_list:
            if isinstance(e, str) and e.startswith("PORT="):
                v = e[5:].strip()
                if v.isdigit():
                    return int(v)

        ilp = container_info.get("internal_listen_port")
        if ilp is not None:
            return int(ilp)
    except (TypeError, ValueError):
        pass
    return None


def _maybe_refresh_runtime_meta(db: Session, deployment: Deployment, server, container_info: dict) -> None:
    """容器外部变更（换镜像/换端口/状态翻转）时刷新运行时元数据。

    fetch_runtime_inference_meta 会新开 SSH + docker exec /proc/<pid>/cmdline，
    单次 ~1s。每个扫描周期对所有部署都跑太贵，所以只在
    status / image / port 任一字段实际变化时才触发。
    """
    # 调用方已对齐过 status/image/port；这里通过对比 yaml_content 的旧值来
    # 判断"是否发生了外部变更"——直接检测 SQLAlchemy 字段历史不可靠，
    # 简化做法：用 inspect info 的关键 fingerprint 与 deployment 当前快照对比
    fingerprint = f"{container_info.get('image','')}|{_extract_effective_port(container_info) or 0}|{container_info.get('status','')}"
    try:
        old_info = json.loads(deployment.yaml_content or "{}")
    except Exception:
        old_info = {}
    old_fingerprint = f"{old_info.get('image','')}|{_extract_effective_port(old_info) or 0}|{old_info.get('status','')}"
    if fingerprint == old_fingerprint:
        return  # 容器没变，跳过昂贵的运行时刷新

    try:
        from services.deployment_runtime_service import fetch_runtime_inference_meta
        meta = fetch_runtime_inference_meta(server, deployment.service_name, deployment.port)
        if not meta:
            return
        if meta.get("protocol"):
            deployment.protocol = meta["protocol"]
        if meta.get("model"):
            deployment.detected_model_name = meta["model"]
        # api_key 已 redact 时不覆盖；只有拿到新值才更新
        if meta.get("api_key"):
            deployment.api_key = meta["api_key"]
        if meta.get("effective_host_port"):
            deployment.port = int(meta["effective_host_port"])
    except Exception as e:
        logger.debug(f"运行时元数据刷新跳过 {deployment.service_name}: {e}")


def _register_image_version(db: Session, image_ref: str, server_id: int | None = None) -> None:
    """扫描时自动登记镜像版本，并记到该服务器的镜像分布。"""
    from services.image_location_service import ensure_image_version, register_ref_on_server

    if server_id is not None and image_ref:
        register_ref_on_server(db, server_id, image_ref, source="scan")
        return
    ensure_image_version(db, image_ref)


def _create_deployment_from_container(
    db: Session, server, container_info: dict, model_id: int
):
    """从容器信息创建部署记录"""
    gpus = container_info.get("gpu_ids", [])
    if not gpus:
        gpus = container_info.get("gpus", ["0"])

    # Convert GPU IDs to string list
    gpu_str = ",".join(str(g) for g in gpus)

    # Detected model name from host mount path or startup config
    detected_name = container_info.get("model_name_from_host") or container_info.get("model_name", "")

    # 新镜像自动登记到 image_versions，并记到该服务器的镜像分布
    _register_image_version(db, container_info.get("image", ""), server.id)

    deploy = Deployment(
        service_name=container_info["name"],
        server_id=server.id,
        model_id=model_id,
        image=container_info.get("image", "unknown"),
        port=container_info.get("port") or 0,
        gpus=gpu_str,
        status="running" if container_info.get("running") else "failed",
        # 扫描导入的外部容器默认不上监控页（v0.0.6），需要公开时手动切换
        visibility="internal",
        yaml_content=json.dumps(container_info, indent=2, ensure_ascii=False),
        from_source="scanned",
        detected_model_name=detected_name if detected_name else None,
    )
    db.add(deploy)
    db.commit()
    db.refresh(deploy)
    logger.info(f"创建部署记录: id={deploy.id}, service_name={deploy.service_name}")

    # 协同变更：扫描发现的 (model, server, path) 同步登记到 ModelLocation
    # （容器在跑 → 模型在该路径实际存在；不登记会让"模型位置"页面/克隆流程看不到这一份）
    model_path = container_info.get("model_path")
    if model_path:
        try:
            from services.model_location_service import upsert_location
            upsert_location(
                db,
                model_id=model_id,
                server_id=server.id,
                path=model_path,
                source="scan",
                verified=True,
            )
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning(
                f"登记 ModelLocation 失败 model={model_id} server={server.id} path={model_path}: {exc}"
            )

    # 新建部署的运行时元数据：用真实存在的 fetch_runtime_inference_meta。
    # （之前调用的 apply_runtime_from_container_info 不存在，ImportError 被
    #   except 静默吞掉，导致新建部署的 protocol/api_key/probe 字段从未填过）
    try:
        from services.deployment_runtime_service import fetch_runtime_inference_meta
        meta = fetch_runtime_inference_meta(server, deploy.service_name, deploy.port)
        if meta:
            if meta.get("protocol"):
                deploy.protocol = meta["protocol"]
            if meta.get("model"):
                deploy.detected_model_name = meta["model"]
            if meta.get("api_key"):
                deploy.api_key = meta["api_key"]
            if meta.get("effective_host_port"):
                deploy.port = int(meta["effective_host_port"])
        db.commit()
        db.refresh(deploy)
    except Exception as e:
        logger.debug(f"新建扫描部署运行时解析跳过: {e}")
