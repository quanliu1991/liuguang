import logging
import re

from services.ssh_service import SSHService

logger = logging.getLogger(__name__)


# 从服务器名解析机型（如 "75-A800-8卡" → A800）
# 仅在 SSH detect 失败且 gpu_name/gpu_memory_mi 均缺失时作为兜底，
# 因为服务器命名规范里显式标注机型属于运维约定的事实而非猜测
_GPU_NAME_PATTERN = re.compile(
    r"\b(A100|A800|H100|H800|H200|H20|B200|L40S|L20|4090D|4090|3090)\b",
    re.IGNORECASE,
)


def infer_gpu_from_server_name(server_name: str | None) -> dict:
    """从服务器名解析 GPU 型号，返回 {'gpu_name': str|None, 'gpu_memory_mi': int|None}。"""
    if not server_name:
        return {"gpu_name": None, "gpu_memory_mi": None}
    m = _GPU_NAME_PATTERN.search(server_name)
    if not m:
        return {"gpu_name": None, "gpu_memory_mi": None}
    gpu_name = m.group(1).upper()
    # 复用 model_location_service.KNOWN_GPU_MEMORY_MI 的显存表
    from services.model_location_service import KNOWN_GPU_MEMORY_MI

    mem_mi = KNOWN_GPU_MEMORY_MI.get(gpu_name)
    return {
        "gpu_name": gpu_name,
        "gpu_memory_mi": mem_mi,
    }


def detect_gpu_meta(server, fallback_to_name: bool = True) -> dict:
    """探测 GPU 名称与单卡显存。

    Args:
        fallback_to_name: SSH 失败或结果为空时，按 server.name 中的机型标注兜底
                          （如 "75-A800-8卡" → A800 80GB）；server.name 未标注则返回 None。

    Returns:
        {"gpu_name": str|None, "gpu_memory_mi": int|None}
    """
    result = _detect_gpu_meta_via_ssh(server)
    if (result["gpu_name"] is None or result["gpu_memory_mi"] is None) and fallback_to_name:
        inferred = infer_gpu_from_server_name(getattr(server, "name", None))
        # SSH 拿到的字段优先（如 gpu_name 有但 memory_mi 没有）
        return {
            "gpu_name": result["gpu_name"] or inferred["gpu_name"],
            "gpu_memory_mi": result["gpu_memory_mi"] or inferred["gpu_memory_mi"],
        }
    return result


def _detect_gpu_meta_via_ssh(server) -> dict:
    """通过 SSH nvidia-smi 实际探测，不做任何兜底。"""
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", 22) or 22,
        )
        exit_code, output, _ = ssh.exec_command(
            "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits"
        )
        if exit_code != 0 or not output.strip():
            return {"gpu_name": None, "gpu_memory_mi": None}
        first_line = output.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) < 2:
            return {"gpu_name": None, "gpu_memory_mi": None}
        gpu_name = parts[0]
        try:
            memory_mi = int(parts[1])
        except ValueError:
            return {"gpu_name": gpu_name, "gpu_memory_mi": None}
        return {"gpu_name": gpu_name, "gpu_memory_mi": memory_mi}
    except Exception as exc:
        logger.warning("GPU 元数据探测失败 %s: %s", server.ip, exc)
        return {"gpu_name": None, "gpu_memory_mi": None}
    finally:
        if ssh:
            ssh.close()


def ensure_servers_gpu_meta(db, servers, force: bool = False) -> int:
    """补全 servers 里缺失 GPU 元数据的条目（写入 DB），返回更新条数。

    优先级（每个字段独立）：
    1. SSH nvidia-smi 实测
    2. 同机型其他服务器的实测显存（避免 "SSH 实测 46068" 与 "名称兜底 49152" 分裂为两组）
    3. server.name 机型标注 + KNOWN_GPU_MEMORY_MI 默认表

    force=True 时即使已有数据也重新探测。
    """
    from services.model_location_service import _gpu_display_name

    # 第一遍：SSH 实测（仅对缺失或 force 的）
    ssh_results: dict[int, dict] = {}
    for s in servers:
        need = force or not s.gpu_name or not s.gpu_memory_mi
        if not need:
            continue
        ssh_results[id(s)] = _detect_gpu_meta_via_ssh(s)

    # 收集本轮 SSH 实测到的 (短机型名 → 单卡显存)，作为同机型兜底来源
    measured_mem_by_short: dict[str, int] = {}
    for s, meta in ssh_results.items():
        if meta["gpu_memory_mi"]:
            short = _gpu_display_name(meta["gpu_name"])
            if short != "unknown":
                measured_mem_by_short.setdefault(short, int(meta["gpu_memory_mi"]))

    # 第二遍：组装最终结果（SSH > 同机型实测 > 名称推断）
    updated = 0
    for s in servers:
        meta = ssh_results.get(id(s))
        if meta is None and (s.gpu_name and s.gpu_memory_mi):
            continue  # 已有完整数据且未强制刷新
        if meta is None:
            meta = {"gpu_name": s.gpu_name, "gpu_memory_mi": s.gpu_memory_mi}
        inferred = infer_gpu_from_server_name(getattr(s, "name", None))
        short = _gpu_display_name(meta["gpu_name"] or inferred["gpu_name"])
        final_name = meta["gpu_name"] or inferred["gpu_name"]
        # 显存：SSH 实测 > 同机型 SSH 实测 > 名称推断默认表
        final_mem = meta["gpu_memory_mi"]
        if not final_mem and short != "unknown":
            final_mem = measured_mem_by_short.get(short) or inferred["gpu_memory_mi"]
        elif not final_mem:
            final_mem = inferred["gpu_memory_mi"]
        if final_name or final_mem:
            s.gpu_name = final_name
            s.gpu_memory_mi = final_mem
            updated += 1
    if updated:
        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("写入 GPU 元数据失败: %s", exc)
            return 0
    return updated
