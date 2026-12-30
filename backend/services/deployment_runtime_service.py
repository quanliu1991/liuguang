"""
Resolve inference endpoint metadata from a running workload: docker inspect + exec,
or when Docker has no usable container — Kubernetes pod command/env + kubectl exec proc argv.

Parses vLLM / hb-serve style argv (--model, --served-model, --api-key, --port, SSL flags, --host)
and network mode / port bindings for accurate curl generation and reachability hints.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from typing import Any, Optional

from services.ssh_service import INFERENCE_PGREP_INNER_SH, SSHService

logger = logging.getLogger(__name__)


def _parse_env_list(env_list: list[str]) -> dict[str, str]:
    d: dict[str, str] = {}
    for e in env_list or []:
        if "=" in e:
            k, v = e.split("=", 1)
            d[k] = v
    return d


def parse_argv_flags(argv: list[str]) -> dict[str, Any]:
    """Parse `--key value`, `--key=value`, boolean `--flag`. Hyphens -> underscores in keys."""
    flags: dict[str, Any] = {}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if not isinstance(tok, str):
            i += 1
            continue
        if tok.startswith("--"):
            if "=" in tok:
                raw_key = tok[2 : tok.index("=")]
                val = tok[tok.index("=") + 1 :]
                flags[raw_key.replace("-", "_")] = val
                i += 1
                continue
            raw_key = tok[2:]
            key = raw_key.replace("-", "_")
            if i + 1 < len(argv):
                nxt = argv[i + 1]
                if isinstance(nxt, str) and not nxt.startswith("-"):
                    flags[key] = nxt
                    i += 2
                    continue
            flags[key] = True
            i += 1
            continue
        i += 1
    return flags


def _first_token(val: str) -> str:
    val = (val or "").strip()
    return val.split()[0] if val else ""


# 挂载路径最后一段经常是这些词，不是可调用的模型名。
# 扫到就写进部署列表，会出现模型名「model / src / run」。
GENERIC_MODEL_TOKENS = frozenset({
    "llm_models", "models", "model", "data", "workspace", "home", "opt",
    "src", "run", "ckpt", "ckpts", "weights", "hf", "checkpoint", "checkpoints",
    "code", "scripts", "logs", "tmp", "cache",
})


def is_generic_model_token(name: str | None) -> bool:
    token = (name or "").strip()
    if not token:
        return True
    token = token.rstrip("/").split("/")[-1].split()[0]
    return token.lower() in GENERIC_MODEL_TOKENS


def _served_raw(flags: dict[str, Any], env: dict[str, str]) -> str:
    """调用名原文（可含多个别名）。不含 --model / MODEL 路径兜底。"""
    raw = flags.get("served_model")
    if isinstance(raw, str) and raw.strip() and not raw.strip().startswith("--"):
        return raw.strip()
    for key in ("served_model_name", "served_model_names", "served_models"):
        value = flags.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for ek in (
        "SERVED_MODEL_NAMES",
        "SERVED_MODEL_NAME",
        "EMBEDDING_MODEL_NAME",
        "MODEL_DISPLAY_NAME",
        "HF_MODEL_ID",
    ):
        ev = env.get(ek, "")
        if isinstance(ev, str) and ev.strip() and "/" not in ev and "\\" not in ev:
            return ev.strip()
    return ""


def served_name_list(flags: dict[str, Any], env: dict[str, str]) -> list[str]:
    """OpenAI `model` 字段接受的名字。空格或逗号分隔的多个别名全部保留。"""
    names: list[str] = []
    for tok in _served_raw(flags, env).replace(",", " ").split():
        if not tok or "/" in tok or "\\" in tok or is_generic_model_token(tok):
            continue
        if tok not in names:
            names.append(tok)
    return names


def served_alias(flags: dict[str, Any], env: dict[str, str]) -> str:
    names = served_name_list(flags, env)
    return names[0] if names else ""


def _container_flags_env(container_info: dict | None) -> tuple[dict[str, Any], dict[str, str]]:
    info = container_info or {}
    env = _parse_env_list(info.get("env") or [])
    argv = [t for t in (info.get("argv") or []) if isinstance(t, str)]
    flags = parse_argv_flags(argv)
    if len(argv) >= 3 and argv[0] in ("bash", "/bin/bash", "sh", "/bin/sh") and argv[1] == "-c":
        flags = {**_extract_flags_from_shell_one_liner(argv[2]), **flags}
    return flags, env


def served_names_from_container(container_info: dict | None) -> list[str]:
    flags, env = _container_flags_env(container_info)
    return served_name_list(flags, env)


def served_alias_from_container(container_info: dict | None) -> str:
    names = served_names_from_container(container_info)
    return names[0] if names else ""


def weights_basename(container_info: dict | None) -> str:
    """权重目录名，用来对上模型库。

    优先启动命令 / MODEL 环境变量抽出的 model_name。model_path 有时是同机
    另一个挂载（容器 MODEL 指向 HengNao，父目录挂载却落在 Qwen 上），不能拿它改 model_id。
    """
    info = container_info or {}
    raw_name = info.get("model_name")
    if isinstance(raw_name, str):
        base = raw_name.strip().split("/")[-1].split()[0]
        if base and "/" not in raw_name and not is_generic_model_token(base):
            return base
    raw_path = info.get("model_path")
    if isinstance(raw_path, str):
        base = raw_path.strip().rstrip("/").split("/")[-1].split()[0]
        if base and not is_generic_model_token(base):
            return base
    return ""


def _gpu_tokens(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
    elif isinstance(value, (list, tuple)):
        parts = [str(p).strip() for p in value]
    else:
        return []
    out: list[str] = []
    for part in parts:
        if not part or part.lower() == "all":
            continue
        # nvidia 设备 UUID 不是卡号，不能跟 nvidia-smi 的序号混在一列里
        if part.upper().startswith("GPU-"):
            continue
        if part not in out:
            out.append(part)
    return out


def _sort_gpu_tokens(tokens: list[str]) -> list[str]:
    def key(token: str) -> tuple:
        return (0, int(token)) if token.isdigit() else (1, token)

    return sorted(dict.fromkeys(tokens), key=key)


def merge_gpu_spec(container_info: dict | None) -> str:
    """部署列表的 GPU 列。

    nvidia-smi 进程快照经常只覆盖到当前有计算的卡（例如 TP=4 只看见 2 张）。
    容器声明的 CUDA_VISIBLE_DEVICES / DeviceIDs 才是占卡范围；进程卡号是它的
    子集时以声明为准，进程出现声明之外的卡时取并集。
    """
    info = container_info or {}
    declared = _gpu_tokens(info.get("gpus"))
    if not declared:
        env = _parse_env_list(info.get("env") or [])
        declared = _gpu_tokens(env.get("CUDA_VISIBLE_DEVICES") or "")
        if not declared:
            visible = env.get("NVIDIA_VISIBLE_DEVICES") or ""
            if visible and visible.lower() != "all" and not visible.upper().startswith("GPU-"):
                declared = _gpu_tokens(visible)
    observed = _gpu_tokens(info.get("gpu_ids"))
    if declared and observed:
        declared_set = set(declared)
        observed_set = set(observed)
        if observed_set <= declared_set:
            chosen = declared
        elif declared_set <= observed_set:
            chosen = observed
        else:
            chosen = list(declared_set | observed_set)
    elif declared:
        chosen = declared
    else:
        chosen = observed
    return ",".join(_sort_gpu_tokens(chosen))


def resolve_inference_identity(flags: dict[str, Any], env: dict[str, str]) -> tuple[str, str]:
    """
    Returns (model_for_openai_api, api_key).
    Prefer CLI --served-model / --served-model-name(s), then env SERVED_MODEL_NAME(S),
    then --model / MODEL path basename.
    """
    served = served_alias(flags, env)

    model_path = flags.get("model") or env.get("MODEL", "")
    if isinstance(model_path, str) and model_path.startswith("--"):
        model_path = ""
    basename = os.path.basename((model_path or "").rstrip("/")) if model_path else ""
    if is_generic_model_token(basename):
        basename = ""

    model_for_api = (served or basename or "").strip()

    api_key = ""
    ak = flags.get("api_key")
    if isinstance(ak, str):
        api_key = ak.strip()
    if not api_key:
        for key in (
            "VLLM_API_KEY",
            "API_KEY",
            "OPENAI_API_KEY",
            "HB_API_KEY",
            "INFERENCE_API_KEY",
            "MODEL_API_KEY",
        ):
            v = env.get(key, "")
            if isinstance(v, str) and v.strip():
                api_key = v.strip()
                break

    return model_for_api, api_key


def _extract_flags_from_shell_one_liner(script: str) -> dict[str, Any]:
    """Regex extract common flags from run.sh / docker CMD -c one-liner."""
    out: dict[str, Any] = {}
    if not script:
        return out
    sl = script.lower()
    if not any(k in sl for k in ("api_server", "embedding", "embeddings", "vllm", "served-model")):
        return out

    patterns = [
        ("served_model", r"--served-model(?:=|\s+)(\S+)"),
        ("served_models", r"--served-models(?:=|\s+)(\S+)"),
        ("served_model_name", r"--served-model-name(?:=|\s+)(\S+)"),
        ("served_model_names", r"--served-model-names(?:=|\s+)(\S+)"),
        ("api_key", r"--api-key(?:=|\s+)(\S+)"),
        ("model", r"--model(?:=|\s+)(\S+)"),
        ("port", r"--port(?:=|\s+)(\d+)"),
        ("ssl_certfile", r"--ssl-certfile(?:=|\s+)(\S+)"),
        ("ssl_keyfile", r"--ssl-keyfile(?:=|\s+)(\S+)"),
    ]
    for key, pat in patterns:
        m = re.search(pat, script)
        if m and m.group(1):
            out[key] = m.group(1).strip().strip("'\"")
    return out


def exec_container_inference_argv(ssh: SSHService, container_name: str) -> Optional[list[str]]:
    """
    Read argv of the running vLLM OpenAI API server process inside the container.
    das-start/hb-serve often use Cmd=['bash','run.sh'] so docker inspect argv misses flags;
    this uses docker exec + /proc/<pid>/cmdline.
    """
    cn = shlex.quote(container_name)
    inner = INFERENCE_PGREP_INNER_SH
    cmd = f"docker exec {cn} sh -c {shlex.quote(inner)}"
    try:
        exit_code, output, _ = ssh.exec_command(cmd, timeout=30)
        if exit_code != 0 or not (output or "").strip():
            return None
        parts = [ln.strip() for ln in output.strip().split("\n") if ln.strip()]
        return parts if len(parts) >= 3 else None
    except Exception as e:
        logger.debug("exec_container_inference_argv failed: %s", e)
        return None


def merge_inference_flags(
    inspect_argv: list[str],
    proc_argv: Optional[list[str]],
) -> dict[str, Any]:
    """
    Merge flag sources: docker Config argv < regex from shell wrapper < live process argv (strongest).
    """
    flags_inspect = parse_argv_flags(inspect_argv or [])
    flags_proc = parse_argv_flags(proc_argv or []) if proc_argv else {}

    shell_flags: dict[str, Any] = {}
    ia = inspect_argv or []
    if len(ia) >= 3 and ia[0] in ("bash", "/bin/bash", "sh", "/bin/sh") and ia[1] == "-c" and isinstance(
        ia[2], str
    ):
        shell_flags = _extract_flags_from_shell_one_liner(ia[2])

    merged = {**flags_inspect, **shell_flags, **flags_proc}
    return merged


def infer_https(flags: dict[str, Any], env: dict[str, str]) -> bool:
    if flags.get("ssl_certfile") or flags.get("ssl_cert_file"):
        return True
    if flags.get("ssl_keyfile") or flags.get("ssl_key_file"):
        return True
    if env.get("SSL_CERTFILE") or env.get("SSL_CERTIFILE") or env.get("SSL_CERTIFICATE_FILE"):
        return True
    if env.get("SSL_KEYFILE"):
        return True
    return False


def tls_enabled_in_container(container_info: dict | None) -> bool:
    """容器启动参数或环境声明了 TLS 证书时，对外端口实际讲 HTTPS。"""
    flags, env = _container_flags_env(container_info)
    return infer_https(flags, env)


def _listen_bind_host(flags: dict[str, Any]) -> Optional[str]:
    h = flags.get("host")
    return str(h).strip() if isinstance(h, str) else None


def is_host_network_mode(network_mode: str) -> bool:
    nm = (network_mode or "").lower()
    return nm == "host" or nm.endswith("network_mode=host")


def resolve_effective_port(
    *,
    flags: dict[str, Any],
    env: dict[str, str],
    inspect: dict[str, Any],
    deploy_port_fallback: int,
) -> tuple[int, bool]:
    """
    Returns (port_on_server_accessible_from_clients, used_mapping).

    For host network, container listen port == host port.
    For bridge, prefer Docker-published host port for the container listen port.
    """
    internal = inspect.get("internal_listen_port")
    raw_listen = flags.get("port") or env.get("PORT")
    listen = deploy_port_fallback
    try:
        if raw_listen is not None and str(raw_listen).isdigit():
            listen = int(raw_listen)
        elif internal is not None:
            listen = int(internal)
    except (TypeError, ValueError):
        listen = deploy_port_fallback

    published = inspect.get("published_ports") or {}
    bindings_detail = inspect.get("port_bindings_detail") or []

    if is_host_network_mode(inspect.get("network_mode") or ""):
        return listen, False

    key = str(listen)
    if key in published:
        return int(published[key]), True

    if bindings_detail:
        for row in bindings_detail:
            if str(row.get("container_port")) == key:
                return int(row["host_port"]), True

    # 兜底：仅在发布端口唯一时才可用——多端口容器（如同时映射业务端口与
    # metrics 9090）时盲取第一个会把 curl/健康探测/连接卡指到错误端口
    if published and len(published) == 1:
        return int(next(iter(published.values()))), True

    return listen, False


def build_external_access_note(
    *,
    host_network: bool,
    bind_listen_host: Optional[str],
    port_bindings_detail: list[dict[str, Any]],
    used_port_mapping: bool,
    server_ip: str,
    effective_port: int,
) -> str:
    """Chinese UX hints for whether curls from outside the host tend to work."""
    bind = (bind_listen_host or "").strip()

    if host_network:
        if bind == "127.0.0.1":
            return (
                "容器使用 host 网络且监听 127.0.0.1，通常只能从 GPU 服务器本机访问，"
                "其它机器与外网无法直接调用。"
            )
        return (
            f"容器使用 host 网络，一般可通过内网地址 https?://{server_ip}:{effective_port} 访问（若防火墙放行）。"
            "外网是否可达取决于安全组/NAT，本平台无法代为确认。"
        )

    if used_port_mapping and port_bindings_detail:
        bad_local_only = all(
            str(b.get("host_ip") or "") in ("127.0.0.1", "::1")
            for b in port_bindings_detail
        )
        if bad_local_only:
            return (
                "端口映射绑定在 127.0.0.1，通常仅本机可访问；"
                "外网与其它主机默认无法使用该映射端口。"
            )
        return (
            f"已配置端口映射，通常可通过 {server_ip}:{effective_port} 从可达该 IP 的网络访问。"
            "若仍不通请检查云安全组与本机防火墙。"
        )

    return (
        "未能从容器配置推断端口映射；若实际为 bridge 网络请确认 docker run -p 映射。"
        f"当前示例仍使用 {server_ip}:{effective_port}。"
    )


def fetch_runtime_inference_meta(
    server,
    service_name: str,
    deploy_port_fallback: int,
) -> Optional[dict[str, Any]]:
    """
    SSH to server: prefer docker inspect + docker exec for live argv.

    If docker inspect fails or the container is not running, fall back to kubectl:
    find a Running pod matching ``service_name``, read pod container spec (command/args/env),
    then ``kubectl exec`` + pgrep + /proc/<pid>/cmdline for the inference process.

    Returns None if neither path yields a running workload.
    """
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", None) or 22,
        )
        info = ssh.inspect_container(service_name)
        used_k8s = False
        proc_argv: Optional[list[str]] = None

        if info and info.get("running"):
            proc_argv = exec_container_inference_argv(ssh, service_name)
        else:
            pod_ref = ssh.kubectl_find_running_pod(service_name)
            if pod_ref:
                kinfo = ssh.kubectl_pod_runtime_inspect(
                    pod_ref["namespace"],
                    pod_ref["pod_name"],
                    pod_ref["container_name"],
                )
                if kinfo and kinfo.get("running"):
                    info = kinfo
                    used_k8s = True
                    proc_argv = ssh.exec_k8s_container_inference_argv(
                        pod_ref["namespace"],
                        pod_ref["pod_name"],
                        pod_ref["container_name"],
                    )
            if info is None or not info.get("running"):
                alt = ssh.docker_find_container_for_deploy(service_name, deploy_port_fallback)
                if alt:
                    alt_info = ssh.inspect_container(alt)
                    if alt_info and alt_info.get("running"):
                        info = alt_info
                        used_k8s = False
                        proc_argv = exec_container_inference_argv(ssh, alt)
                        logger.info(
                            "docker fallback resolved workload %r -> container %r (port_hint=%s)",
                            service_name,
                            alt,
                            deploy_port_fallback,
                        )
            if info is None or not info.get("running"):
                crid = ssh.crictl_pick_container_for_hint(service_name, deploy_port_fallback)
                if crid:
                    cinfo = ssh.inspect_k8s_container(crid)
                    if cinfo and cinfo.get("running"):
                        info = cinfo
                        used_k8s = False
                        proc_argv = ssh.exec_crictl_container_inference_argv(crid)
                        tail = crid[-12:] if len(crid) >= 12 else crid
                        logger.info(
                            "crictl fallback resolved workload %r -> id …%s",
                            service_name,
                            tail,
                        )

        if not info:
            return None
        if not info.get("running"):
            return None

        argv = info.get("argv") or []
        env = _parse_env_list(info.get("env") or [])
        flags = merge_inference_flags(argv, proc_argv)

        model_for_api, api_key = resolve_inference_identity(flags, env)
        https = infer_https(flags, env)

        effective_port, used_mapping = resolve_effective_port(
            flags=flags,
            env=env,
            inspect=info,
            deploy_port_fallback=deploy_port_fallback,
        )

        nm = info.get("network_mode") or ""
        host_net = is_host_network_mode(nm)
        bind_host = _listen_bind_host(flags)

        note = build_external_access_note(
            host_network=host_net,
            bind_listen_host=bind_host,
            port_bindings_detail=info.get("port_bindings_detail") or [],
            used_port_mapping=used_mapping,
            server_ip=server.ip,
            effective_port=effective_port,
        )

        listen_c = effective_port
        try:
            if flags.get("port") is not None and str(flags.get("port")).isdigit():
                listen_c = int(flags["port"])
            elif env.get("PORT") and str(env["PORT"]).strip().isdigit():
                listen_c = int(env["PORT"])
            elif info.get("internal_listen_port") is not None:
                listen_c = int(info["internal_listen_port"])
        except (TypeError, ValueError):
            listen_c = effective_port

        meta_source = "kubernetes" if used_k8s else "container"
        pod_or_container_ip = (info.get("container_ipv4") or "").strip()
        out: dict[str, Any] = {
            "source": meta_source,
            "model": model_for_api,
            "api_key": api_key,
            "protocol": "https" if https else "http",
            "container_ipv4": pod_or_container_ip,
            "listen_port_container": listen_c,
            "effective_host_port": effective_port,
            "network_mode": nm,
            "host_network": host_net,
            "port_mapped": used_mapping,
            "listen_bind_host": bind_host,
            "tls_enabled": https,
            "external_access_note": note,
            "port_bindings_detail": info.get("port_bindings_detail") or [],
        }
        if used_k8s:
            out["k8s_namespace"] = info.get("k8s_namespace")
            out["k8s_pod"] = info.get("k8s_pod")
            out["k8s_container"] = info.get("k8s_container")
        return out
    except Exception as e:
        logger.warning(f"fetch_runtime_inference_meta failed for {service_name}: {e}")
        return None
    finally:
        if ssh:
            try:
                ssh.close()
            except Exception:
                pass
