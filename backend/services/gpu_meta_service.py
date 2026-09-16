import logging

from services.ssh_service import SSHService

logger = logging.getLogger(__name__)


def detect_gpu_meta(server) -> dict:
    """SSH 探测 GPU 名称与单卡显存。

    Returns:
        {"gpu_name": str|None, "gpu_memory_mi": int|None}
    """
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
