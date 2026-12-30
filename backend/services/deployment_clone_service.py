"""克隆已有部署到另一台服务器 / 其他显卡。

源部署的 yaml_content 在容器扫描时已存了完整的容器信息（image / argv / env /
mounts / gpu_ids），克隆流程：
1. 从源 yaml_content 解析 image、模型路径、端口、tensor_parallel、关键 vLLM 参数
2. 在目标服务器上挑 GPU（自动选空闲；用户可显式覆盖）
3. 决定端口（复用源端口；占用则向 +1 探测空闲端口）
4. 模型在目标不存在时 rsync 同步（复用 deploy_service 的 sync_model_rsync）
5. 渲染 vllm-chat 模板 + docker run 启动（与正常部署共用 _run_deployment_impl）
"""
import json
import logging
import re
from typing import Any, Optional

from sqlalchemy.orm import Session

from database.models import Deployment, Model, ModelLocation, Server
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)


# 从源容器 argv / env 中提取与部署强相关的参数
# tensor_parallel_size 决定 GPU 数；max_model_len / gpu_memory_utilization / dtype
# 直接影响显存占用，必须保留原值；served-model-name 用于 OpenAI API 调用方
_VLLM_FLAG_KEYS = (
    "tensor_parallel_size",
    "max_model_len",
    "gpu_memory_utilization",
    "dtype",
    "enforce_eager",
    "max_num_seqs",
    "served_model_name",
    "enable_auto_tool_choice",
    "tool_call_parser",
)


# vLLM 调用约定随版本演进：
# - 旧版（< v0.6）：ENTRYPOINT=[nvidia_entrypoint.sh]，CMD=[python3, -m, vllm.entrypoints.openai.api_server, --model, ...]
# - 新版（v0.6+ 镜像）：ENTRYPOINT=["vllm","serve"]，CMD=[<model_path>, --tensor-parallel-size, ...]
# 解析时优先用 Config.Cmd（真正传给 vLLM 的参数），再决定是否拼 entrypoint。
# 检测方式：entrypoint 末尾是 "serve" / "api_server" → 该 entrypoint 是 vLLM 子命令本身，不应再拼到 CMD 前
_VLLM_ENTRYPOINT_TAIL_TOKENS = {"serve", "api_server"}


# env 过滤：只保留与部署相关的变量（基础变量/镜像构建元数据/K8s 注入噪声全部剔除）
ENV_BASE_SKIP = {
    "PATH", "HOME", "HOSTNAME", "LANG", "LC_ALL", "PWD", "SHLVL",
    "TERM", "NVARCH", "NVIDIA_REQUIRE_CUDA", "NVIDIA_DRIVER_CAPABILITIES",
    "CUDA_VERSION", "LD_LIBRARY_PATH", "PYTHON_VERSION",
    # NVIDIA CUDA 镜像基础变量（与部署逻辑无关，塞进新部署只会污染）
    "NVIDIA_VISIBLE_DEVICES", "NVIDIA_PRODUCT_NAME",
    "NCCL_VERSION",
    # 模板会显式渲染的项（PORT/MODEL/TENSOR_PARALLEL_SIZE/MAX_MODEL_LEN/GPU_MEMORY_UTILIZATION），
    # 排除避免源里过期的值跟模板默认叠加产生冲突
    "PORT", "MODEL", "TENSOR_PARALLEL_SIZE",
}


def _is_env_noise(k: str) -> bool:
    return (
        k.startswith("NV_")
        or k.startswith("NVLIB")
        or "CUDA" in k
        # vLLM 官方镜像在 ENV 里写死的构建/版本元数据（VLLM_BUILD_COMMIT、VLLM_IMAGE_TAG 等），
        # 跟部署逻辑无关——保留会让快照 extra_env 充满几十 KB 的 buildkite URL 噪声
        or k.startswith("VLLM_BUILD_")
        or k == "VLLM_IMAGE_TAG"
        or k == "VLLM_USAGE_SOURCE"
        # uv / pip / Debian 基础镜像变量
        or k.startswith("UV_")
        or k == "DEBIAN_FRONTEND"
        or k.startswith("PIP_")
        # Kubernetes 服务发现注入的 SERVICE/PORT 变量（HN_*_SERVICE_PORT_* 等几百个）
        or "_SERVICE_PORT" in k
        or "_PORT_" in k
        or k.endswith("_SERVICE_HOST")
        or "_TCP_ADDR" in k
        or "_TCP_PORT" in k
        or "_TCP_PROTO" in k
        or k.startswith("KUBERNETES_")
    )


def filter_noise_env(env: dict[str, str]) -> dict[str, str]:
    """剔除镜像/K8s 噪声 env，只留业务相关变量。保存方案与算指纹共用同一口径。"""
    return {
        k: v for k, v in (env or {}).items()
        if k not in ENV_BASE_SKIP and not _is_env_noise(k)
    }


def _split_vllm_argv(info: dict[str, Any], argv: list[str]) -> tuple[list[str], bool]:
    """根据容器 entrypoint 判断真实 vLLM argv 与是否新版 'vllm serve' 写法。

    Args:
        info: docker inspect 解析出的 dict（含 entrypoint / command / argv）
        argv: 兜底用的拼接 argv

    Returns:
        (vllm_argv, is_vllm_serve_style)
        - vllm_argv: 真正传给 vLLM 的参数列表（不含 entrypoint 中的 'vllm serve'）
        - is_vllm_serve_style: True 表示镜像 ENTRYPOINT 已是 ["vllm","serve"]，
          渲染 yaml 时 command 不能再用 'python3 -m vllm.entrypoints.openai.api_server' 写法
    """
    entrypoint = [str(t) for t in (info.get("entrypoint") or []) if isinstance(t, str)]
    command = [str(t) for t in (info.get("command") or []) if isinstance(t, str)]

    # case 1: 新版镜像 — entrypoint 含 "vllm serve"（或末尾是 serve/api_server）
    if entrypoint:
        tail = entrypoint[-1]
        if "vllm" in entrypoint and (tail in _VLLM_ENTRYPOINT_TAIL_TOKENS or "serve" in entrypoint):
            # command 才是真正的 vLLM 参数
            return (command or argv, True)

    # case 2: 旧版镜像 — entrypoint 是 nvidia_entrypoint.sh / 空，CMD 即 vLLM argv
    if command:
        return (command, False)

    # case 3: 只有拼接的 argv，按内容判断写法
    if argv and argv[:2] == ["vllm", "serve"]:
        return (argv[2:], True)
    if argv and argv[:1] == ["vllm"]:
        return (argv[1:], True)
    return (argv, False)


def parse_clone_spec(source: Deployment) -> dict[str, Any]:
    """从源部署 yaml_content 提取克隆所需的部署参数。

    Returns:
        {
          "image": str,
          "port": int,
          "tp_size": int,
          "gpu_count": int,
          "model_path": str,        # 源服务器上的实际路径
          "vllm_flags": dict,       # --tensor-parallel-size 等参数
          "env": dict,              # 容器 env（已剥离 PATH 等基础变量）
          "vllm_command": list,     # 真实 vLLM 启动参数（不含 entrypoint），用于渲染 yaml
          "is_vllm_serve_style": bool,  # 镜像 ENTRYPOINT 是否已是 ["vllm","serve"]
        }
    """
    try:
        info = json.loads(source.yaml_content or "{}")
    except json.JSONDecodeError:
        info = {}

    raw_argv = info.get("argv") or []
    env_list = info.get("env") or []
    env_dict: dict[str, str] = {}
    for e in env_list:
        if "=" in e:
            k, v = e.split("=", 1)
            env_dict[k] = v

    # 关键修复：分开解析 entrypoint vs command，避免把 "vllm serve" 当 vLLM 标志
    argv, is_vllm_serve_style = _split_vllm_argv(info, raw_argv)

    # 从 argv 解析 --key value / --key=value
    flags: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if not isinstance(tok, str) or not tok.startswith("--"):
            i += 1
            continue
        if "=" in tok:
            k, v = tok[2:].split("=", 1)
            flags[k.replace("-", "_")] = v
            i += 1
            continue
        k = tok[2:].replace("-", "_")
        if i + 1 < len(argv) and isinstance(argv[i + 1], str) and not argv[i + 1].startswith("-"):
            flags[k] = argv[i + 1]
            i += 2
        else:
            flags[k] = True
            i += 1

    # 模型路径：vllm serve 风格下模型是第一个位置参数（无 --model 前缀）
    positional_model = ""
    if is_vllm_serve_style and argv:
        first = argv[0]
        if isinstance(first, str) and first.startswith("/") and not first.startswith("--"):
            positional_model = first

    # 优先从 argv/env 取实际挂载的模型路径（容器内视角），再从 mounts 还原宿主路径；
    # info["model_path"] 是容器扫描提取的宿主路径，作为兜底
    model_path = (
        flags.get("model")
        or positional_model
        or env_dict.get("MODEL")
        or info.get("model_path")
        or ""
    )
    if model_path.startswith("/workspace/") and info.get("mounts"):
        for mount in info.get("mounts") or []:
            dest = (mount.get("Destination") or "").rstrip("/")
            src = (mount.get("Source") or "").rstrip("/")
            if not dest or not src:
                continue
            if dest == model_path or model_path.startswith(dest + "/"):
                # 还原：把容器内前缀替换为宿主前缀
                model_path = src + model_path[len(dest):]
                break

    port = source.port or 0
    if not port:
        raw_port = flags.get("port") or env_dict.get("PORT")
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            port = 0

    try:
        tp_size = int(flags.get("tensor_parallel_size") or env_dict.get("TENSOR_PARALLEL_SIZE") or 1)
    except (TypeError, ValueError):
        tp_size = 1

    gpu_count = len((info.get("gpu_ids") or []) or []) or tp_size

    # 只保留与 vLLM 启动相关的 flag，避免噪声
    vllm_flags = {k: v for k, v in flags.items() if k in _VLLM_FLAG_KEYS}

    filtered_env = filter_noise_env(env_dict)

    # 额外挂载（vLLM 源码 overlay、配置目录等）——排除模型挂载和系统挂载，
    # 其余原样保留（含 :ro 修饰符），保证克隆/方案部署行为与源一致
    extra_volumes: list[str] = []
    seen_model_src = (model_path or "").rstrip("/")
    for mount in info.get("mounts") or []:
        src = (mount.get("Source") or "").rstrip("/")
        dst = (mount.get("Destination") or "").rstrip("/")
        if not src or not dst:
            continue
        if src == seen_model_src:
            continue
        if src == "/etc/localtime" or dst == "/etc/localtime":
            continue
        if dst == "/opt/runtime_data":  # key 目录，由模板 key_path 单独处理
            continue
        # 模板会按「模型目录 → /workspace/<模型名>」再挂一次。
        # 只跳过与这一挂载完全相同的项。父目录挂载（/data/models → /workspace/models）
        # 必须保留，否则命令里的 /workspace/models/<模型名> 在容器内不存在。
        model_dir_name = seen_model_src.split("/")[-1] if seen_model_src else ""
        template_dest = f"/workspace/{model_dir_name}" if model_dir_name else ""
        if template_dest and dst == template_dest and src == seen_model_src:
            continue
        # 还原 :ro / :rw 等修饰符（mounts 里是分开字段）
        mode = mount.get("Mode") or ""
        extra_volumes.append(f"{src}:{dst}:{mode}" if mode else f"{src}:{dst}")

    return {
        "image": info.get("image") or source.image or "",
        "port": port,
        "tp_size": tp_size,
        "gpu_count": gpu_count,
        "model_path": model_path,
        "vllm_flags": vllm_flags,
        "env": filtered_env,
        "extra_volumes": extra_volumes,
        # 真实 vLLM 启动参数（已剥离 entrypoint），用于渲染 yaml 的 command
        "vllm_command": argv,
        "is_vllm_serve_style": is_vllm_serve_style,
    }


def _find_model_for_spec(db: Session, spec: dict[str, Any]) -> Optional[Model]:
    """根据 spec.model_path 反查 Model（按 Model.path / ModelLocation.path 匹配）。"""
    path = (spec.get("model_path") or "").rstrip("/")
    if not path:
        return None
    # 1) Model.path 精确
    m = db.query(Model).filter(Model.path == path).first()
    if m:
        return m
    # 2) ModelLocation.path（任何服务器）
    loc = db.query(ModelLocation).filter(ModelLocation.path == path).first()
    if loc:
        return db.query(Model).filter(Model.id == loc.model_id).first()
    # 3) Model.path 尾段匹配（路径在多台机器上 prefix 不同但模型名相同的场景）
    tail = path.split("/")[-1]
    if tail:
        m = db.query(Model).filter(Model.path.endswith(f"/{tail}")).first()
        if m:
            return m
    return None


def pick_free_gpus(server: Server, count: int, exclude_used_above_mi: int = 100) -> list[int]:
    """在目标服务器挑 N 张空闲 GPU（显存占用低于阈值）。

    Args:
        server: 目标服务器
        count: 需要 GPU 张数
        exclude_used_above_mi: 已用显存超过该值视为被占用

    Raises:
        RuntimeError: SSH 失败 / 没有足够空闲 GPU
    """
    ssh = SSHService(
        host=server.ip,
        username=server.ssh_user,
        key_content=server.ssh_key or None,
        port=server.ssh_port or 22,
    )
    try:
        ec, out, err = ssh.exec_command(
            "nvidia-smi --query-gpu=index,memory.used --format=csv,noheader,nounits"
        )
        if ec != 0:
            raise RuntimeError(f"无法获取 GPU 状态: {err}")
        free: list[int] = []
        for line in out.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 2:
                continue
            try:
                idx = int(parts[0])
                # nvidia-smi 带 " MiB" 后缀（未加 nounits），剥掉
                used_raw = parts[1].replace("MiB", "").replace("MiB", "").strip()
                used_mi = int(used_raw)
            except ValueError:
                continue
            if used_mi <= exclude_used_above_mi:
                free.append(idx)
        if len(free) < count:
            raise RuntimeError(
                f"目标服务器 {server.name} 空闲 GPU 不足: 需要 {count} 张, 仅 {len(free)} 张空闲 ({free})"
            )
        return free[:count]
    finally:
        ssh.close()


def pick_free_port(server: Server, prefer: int) -> int:
    """复用源端口；被占用则向 +1 探测空闲端口，最多尝试 50 次。"""
    ssh = SSHService(
        host=server.ip,
        username=server.ssh_user,
        key_content=server.ssh_key or None,
        port=server.ssh_port or 22,
    )
    try:
        # ss 不存在时 grep 空输入退出 1 会把所有端口误判为空闲；
        # 一次性探测（工具存在 + 全量监听列表），再本地匹配
        ec, out, _ = ssh.exec_command("command -v ss >/dev/null 2>&1 && ss -tln")
        if ec != 0 or not out.strip():
            logger.warning("pick_free_port: 远端无 ss 或执行失败，回退源端口（不校验占用）")
            return prefer
        listening = out
        for offset in range(50):
            candidate = prefer + offset
            # 精确匹配 "IP:PORT "（ss 输出列以空格分隔），避免 8000 误中 18000
            if not re.search(rf":{candidate}\s", listening):
                return candidate
        raise RuntimeError(f"端口 {prefer}~{prefer+49} 都被占用")
    finally:
        ssh.close()


def _is_snapshot(source) -> bool:
    """检测 source 是否为 DeploymentSnapshot（duck-typed：有 source_deployment_id 属性）。"""
    return hasattr(source, "source_deployment_id")


def _snapshot_spec(snap) -> dict[str, Any]:
    """从 DeploymentSnapshot 提取与 parse_clone_spec 等价的 spec。

    snapshot 已在保存时调用了 serialize_deployment → parse_clone_spec，
    这里直接从持久化字段还原，避免重新解析 yaml_content。
    """
    try:
        extra_env = json.loads(snap.extra_env or "{}")
    except (json.JSONDecodeError, TypeError):
        extra_env = {}
    try:
        vllm_flags = json.loads(snap.vllm_flags or "{}")
    except (json.JSONDecodeError, TypeError):
        vllm_flags = {}
    try:
        vllm_command = json.loads(snap.vllm_command or "[]")
    except (json.JSONDecodeError, TypeError):
        vllm_command = []
    try:
        extra_volumes = json.loads(snap.extra_volumes or "[]")
    except (json.JSONDecodeError, TypeError):
        extra_volumes = []
    return {
        "image": snap.image,
        "port": snap.port or 0,
        "tp_size": 1,
        "gpu_count": snap.gpu_count or 1,
        "model_path": snap.source_model_path or "",
        "vllm_flags": vllm_flags,
        "env": extra_env,
        "extra_volumes": extra_volumes,
        "vllm_command": vllm_command,
        "is_vllm_serve_style": bool(snap.is_vllm_serve_style),
        "_snapshot_model_id": snap.model_id,
    }


def build_clone_payload(
    db: Session,
    source,
    target_server: Server,
    *,
    service_name: Optional[str] = None,
    gpus: Optional[str] = None,
    port: Optional[int] = None,
    template_name: str = "",
) -> dict[str, Any]:
    """组装克隆所需的 DeployCreate 等价字段（不真正部署）。

    Args:
        source: Deployment（在线部署克隆）或 DeploymentSnapshot（从方案实例化）
        target_server: 目标服务器
        service_name: 新服务名；空则自动 <源名>-clone 或 <源名>-from-plan
        gpus: 形如 "0,1"；空则自动挑空闲
        port: 端口；空则复用源端口，占用则 +1

    Returns:
        {
          "service_name", "server_id", "model_id", "image", "port", "gpus",
          "template_name", "service_type", "extra_env" (dict)
        }
    """
    is_snap = _is_snapshot(source)
    spec = _snapshot_spec(source) if is_snap else parse_clone_spec(source)

    # 模型反查：snapshot 优先用 model_id 直查；deployment 同样可用行上的
    # model_id 直查（yaml_content 为空或降级时 spec.model_path 解析不出，
    # 但 Deployment.model_id 是外键，永远可信）；两者都失败再走路径反查
    model = None
    row_model_id = getattr(source, "model_id", None)
    if not is_snap and row_model_id:
        model = db.query(Model).filter(Model.id == int(row_model_id)).first()
    if is_snap and spec.get("_snapshot_model_id"):
        model = db.query(Model).filter(Model.id == int(spec["_snapshot_model_id"])).first()
    if not model:
        model = _find_model_for_spec(db, spec)
    if not model:
        raise ValueError(
            f"源部署引用的模型 {spec.get('model_path')} 在模型表中找不到，请先在模型页登记"
        )

    # GPU：用户显式给 → 直接用；否则自动挑
    if gpus:
        gpu_list = [g.strip() for g in gpus.split(",") if g.strip()]
    else:
        # 降级内容（yaml_content 空/解析失败）时 spec.gpu_count 兜底为 1，
        # 不能信——用部署行上记录的真实卡数
        need = spec["gpu_count"]
        if not is_snap and need <= 1:
            row_gpus = [g for g in (getattr(source, "gpus", "") or "").split(",") if g.strip()]
            if len(row_gpus) > 1:
                need = len(row_gpus)
        gpu_list = pick_free_gpus(target_server, need)
    gpus_str = ",".join(str(g) for g in gpu_list)

    # 端口：用户显式给 → 用；否则复用源端口，占用则自动 +1
    final_port = port if port else pick_free_port(target_server, spec["port"] or 34001)

    # 服务名：deployment 默认 "<源名>-clone"，snapshot 默认 "<源名>-from-plan"
    # 注意括号：快照行用 source_service_name（可能为 NULL 的历史行），
    # Deployment 行用 service_name——快照模型没有该列，误访问会 AttributeError
    base_name = (
        (source.source_service_name or "")
        if is_snap
        else source.service_name
    )
    if not base_name:
        base_name = f"snapshot-{getattr(source, 'id', 'x')}"
    suffix = "from-plan" if is_snap else "clone"
    # 先剥离源名尾部的历史克隆后缀再追加，杜绝 clone-clone-clone 链
    base_name = re.sub(rf"-(?:{re.escape(suffix)})(?:\d+)?$", "", base_name)
    final_name = service_name or f"{base_name}-{suffix}"
    existing = db.query(Deployment).filter(
        Deployment.service_name == final_name,
        Deployment.server_id == target_server.id,
    ).first()
    if existing:
        n = 1
        while True:
            candidate = f"{base_name}-{suffix}{n}"
            if not db.query(Deployment).filter(
                Deployment.service_name == candidate,
                Deployment.server_id == target_server.id,
            ).first():
                final_name = candidate
                break
            n += 1

    # extra_env：vllm flags + 容器 env 合并，后端 _run_deployment_impl
    # 渲染 yaml 时会把这些塞进模板环境变量
    extra_env: dict[str, Any] = {}
    for k, v in spec["env"].items():
        extra_env[k] = v
    for k, v in spec["vllm_flags"].items():
        extra_env[k.upper()] = v  # 模板里环境变量都是大写
    # tp_size 由 gpus 数量决定，不读源值——无条件覆盖：
    # 源 TP=4 克隆到 1 卡时若不覆盖，残留的 TENSOR_PARALLEL_SIZE=4
    # 会让 vLLM 在单卡上起 4 个 worker 直接失败
    extra_env["TENSOR_PARALLEL_SIZE"] = str(len(gpu_list))

    # 两分支曾写成 `(A if is_snap else A)` 的复制粘贴残留；Deployment 与
    # DeploymentSnapshot 都有这两个属性，直接取值即可
    src_template = source.template_name or ""
    src_service_type = source.service_type or "chat"
    api_key = (getattr(source, "api_key", None) or "").strip()
    if not api_key:
        api_key = str(extra_env.get("VLLM_API_KEY") or extra_env.get("API_KEY") or "").strip()
    protocol = (getattr(source, "protocol", None) or "").strip().lower() or "http"

    return {
        "service_name": final_name,
        "server_id": target_server.id,
        "model_id": model.id,
        "image": spec["image"],
        "port": final_port,
        "gpus": gpus_str,
        "template_name": template_name or (src_template or "vllm-chat"),
        "service_type": src_service_type,
        # 可见性随源部署携带（v0.0.6：internal 默认不上监控页）
        "visibility": getattr(source, "visibility", None) or "internal",
        "api_key": api_key,
        "protocol": protocol if protocol in ("http", "https") else "http",
        "extra_env": extra_env,
        # 渲染 yaml 时直接复用原始 vLLM 启动参数（已剥离 entrypoint）；
        # 镜像 ENTRYPOINT 为 ["vllm","serve"] 的场景必须用此参数否则 vLLM 报 unrecognized arguments
        "vllm_command": spec.get("vllm_command") or [],
        "is_vllm_serve_style": bool(spec.get("is_vllm_serve_style")),
        "extra_volumes": spec.get("extra_volumes") or [],
        # 给上层做后续提示，不入 Deployment 表
        "_source_model_path": spec["model_path"],
        "_target_model_missing": _model_missing_on_target(db, model.id, target_server.id),
        "_source_is_snapshot": is_snap,
    }


def _model_missing_on_target(db: Session, model_id: int, target_server_id: int) -> bool:
    """检查目标服务器是否已有该模型；用于决定 rsync 是否需要跑。"""
    loc = (
        db.query(ModelLocation)
        .filter(
            ModelLocation.model_id == model_id,
            ModelLocation.server_id == target_server_id,
        )
        .first()
    )
    return not loc


def preview_clone(db: Session, deployment_id: int, target_server_id: int) -> dict[str, Any]:
    """只组装克隆参数不真正部署，给前端弹窗/Agent 工具展示。"""
    source = db.query(Deployment).filter(Deployment.id == deployment_id).first()
    if not source:
        raise ValueError(f"源部署 {deployment_id} 不存在")
    target = db.query(Server).filter(Server.id == target_server_id).first()
    if not target:
        raise ValueError(f"目标服务器 {target_server_id} 不存在")
    payload = build_clone_payload(db, source, target)
    payload["source_service_name"] = source.service_name
    payload["source_server_id"] = source.server_id
    payload["target_server_name"] = target.name
    return payload
