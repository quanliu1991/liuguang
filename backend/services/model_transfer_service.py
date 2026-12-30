import logging
import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# Transfer state: {transfer_id: TransferProgress}
_transfer_state: dict[str, "TransferProgress"] = {}
_state_lock = threading.Lock()


@dataclass
class TransferProgress:
    transfer_id: str
    model_name: str
    source_path: str
    target_path: str
    total_bytes: int = 0
    transferred_bytes: int = 0
    speed_bps: float = 0.0
    percent: float = 0.0
    status: str = "pending"  # pending | syncing | done | failed | cancelled
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    callbacks: list[Callable] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "transfer_id": self.transfer_id,
            "model_name": self.model_name,
            "source_path": self.source_path,
            "target_path": self.target_path,
            "total_bytes": self.total_bytes,
            "transferred_bytes": self.transferred_bytes,
            "total_gb": round(self.total_bytes / 1024 / 1024 / 1024, 2),
            "transferred_gb": round(self.transferred_bytes / 1024 / 1024 / 1024, 2),
            "speed_bps": self.speed_bps,
            "speed_mbps": round(self.speed_bps / 1024 / 1024, 2),
            "percent": round(self.percent, 1),
            "status": self.status,
            "error": self.error,
        }


def get_transfer(transfer_id: str) -> Optional[TransferProgress]:
    with _state_lock:
        return _transfer_state.get(transfer_id)


def set_transfer(transfer_id: str, progress: TransferProgress):
    with _state_lock:
        _transfer_state[transfer_id] = progress
        # 回调在锁外调用：回调里若调 cancel_transfer（同一把不可重入锁）会死锁
        callbacks = list(progress.callbacks)
    for cb in callbacks:
        try:
            cb(progress.to_dict())
        except Exception:
            pass


def cancel_transfer(transfer_id: str) -> bool:
    with _state_lock:
        tp = _transfer_state.get(transfer_id)
        if tp and tp.status == "syncing":
            tp.status = "cancelled"
            return True
        return False


def _get_dir_size(path: str) -> int:
    """Get total size of a directory in bytes."""
    total = 0
    try:
        for dirpath, dirnames, filenames in os.walk(path):
            for f in filenames:
                fp = os.path.join(dirpath, f)
                if os.path.isfile(fp):
                    total += os.path.getsize(fp)
    except Exception as e:
        logger.warning(f"计算目录大小失败 {path}: {e}")
    return total


def _parse_rsync_progress(line: str, tp: TransferProgress):
    """Parse rsync --info=progress2 output like '34.20G 42% 12.34MB/s'."""
    match = re.search(
        r"([\d.]+)\s+([\d.]+)%\s+([\d.]+)([KMGT]?B)/s", line
    )
    if match:
        transferred_str = match.group(1)
        tp.percent = float(match.group(2))
        speed_val = float(match.group(3))
        speed_unit = match.group(4)
        unit_multiplier = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4}
        tp.speed_bps = speed_val * unit_multiplier.get(speed_unit, 1)

        # Parse transferred bytes from human readable
        t_val = float(transferred_str)
        if t_val < 100:
            tp.transferred_bytes = int(t_val * 1024**3)  # likely GB
        elif t_val < 100000:
            tp.transferred_bytes = int(t_val * 1024**2)  # likely MB
        else:
            tp.transferred_bytes = int(t_val * 1024)  # likely KB

        if tp.total_bytes > 0:
            tp.transferred_bytes = int(tp.total_bytes * tp.percent / 100)


def _ensure_rsync_installed(host: str, user: str, key_content: str, port: int = 22) -> bool:
    """Check if rsync is available on remote server, attempt install if not."""
    from services.ssh_service import SSHService

    ssh = None
    try:
        ssh = SSHService(host=host, username=user, key_content=key_content, port=port)
        exit_code, output, _ = ssh.exec_command("which rsync 2>/dev/null")
        if exit_code == 0 and output.strip():
            return True

        # Try to install rsync
        logger.info("rsync 未安装，尝试自动安装...")
        for cmd in [
            "apt-get update -qq && apt-get install -y -qq rsync",
            "yum install -y rsync",
            "dnf install -y rsync",
        ]:
            exit_code, _, _ = ssh.exec_command(cmd, timeout=120)
            if exit_code == 0:
                logger.info("rsync 安装成功")
                return True

        return False
    except Exception as e:
        logger.error(f"rsync 检查/安装失败: {e}")
        return False
    finally:
        if ssh is not None:
            ssh.close()


def sync_model_rsync(
    transfer_id: str,
    model_name: str,
    local_path: str,
    remote_host: str,
    remote_user: str,
    remote_key_content: str,
    remote_path: str,
    ssh_port: int = 22,
) -> TransferProgress:
    """Sync model directory to remote server using rsync over SSH.

    Uses rsync with progress parsing and WebSocket-ready callbacks.
    Falls back to SCP if rsync fails.
    """
    if not os.path.exists(local_path):
        tp = TransferProgress(
            transfer_id=transfer_id,
            model_name=model_name,
            source_path=local_path,
            target_path=remote_path,
            status="failed",
            error=f"本地路径不存在: {local_path}",
        )
        set_transfer(transfer_id, tp)
        return tp

    total_size = _get_dir_size(local_path)

    tp = TransferProgress(
        transfer_id=transfer_id,
        model_name=model_name,
        source_path=local_path,
        target_path=remote_path,
        total_bytes=total_size,
        status="syncing",
        started_at=time.time(),
    )
    set_transfer(transfer_id, tp)

    # Ensure rsync on remote
    if not _ensure_rsync_installed(remote_host, remote_user, remote_key_content, ssh_port):
        logger.warning("远程服务器无法安装 rsync，使用 scp fallback")
        return _sync_model_scp(transfer_id, model_name, local_path, remote_host, remote_user, remote_key_content, remote_path, ssh_port)

    # Write SSH key to temp file for rsync
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as kf:
        kf.write(remote_key_content)
        kf.flush()
        key_file = kf.name

    try:
        os.chmod(key_file, 0o600)

        # 列表参数 + shell=False：local_path/remote_path 来自用户可控的 Model.path，
        # 拼接 shell 字符串会被注入任意命令；作为独立 argv 传递则仅是路径字面量。
        # rsync 的 -e 选项值是一个完整 argv（rsync 内部不再走 shell），ssh 选项在此内联。
        ssh_options = (
            f"ssh -p {int(ssh_port)} -i {shlex.quote(key_file)} "
            f"-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
        )
        rsync_cmd = [
            "rsync", "-avz", "--info=progress2", "--partial", "--timeout=3600",
            "-e", ssh_options,
            f"{local_path}/",
            f"{remote_user}@{remote_host}:{remote_path}/",
        ]

        logger.info(
            f"[Transfer {transfer_id}] rsync 命令: {' '.join(rsync_cmd)}"
        )

        process = subprocess.Popen(
            rsync_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        if process.stdout:
            for line in process.stdout:
                line = line.strip()
                if not line:
                    continue

                _parse_rsync_progress(line, tp)
                set_transfer(transfer_id, tp)

                if tp.status == "cancelled":
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    tp.status = "cancelled"
                    tp.error = "用户取消传输"
                    tp.finished_at = time.time()
                    set_transfer(transfer_id, tp)
                    return tp

        returncode = process.wait()

        if returncode != 0:
            logger.warning(f"rsync 返回码 {returncode}, 尝试 scp fallback")
            return _sync_model_scp(transfer_id, model_name, local_path, remote_host, remote_user, remote_key_content, remote_path, ssh_port)

        # Done
        tp.status = "done"
        tp.percent = 100.0
        tp.transferred_bytes = total_size
        tp.finished_at = time.time()
        set_transfer(transfer_id, tp)
        logger.info(f"[Transfer {transfer_id}] 模型同步成功 (rsync)")

    except Exception as e:
        logger.warning(f"rsync 异常: {e}, 尝试 scp fallback")
        return _sync_model_scp(transfer_id, model_name, local_path, remote_host, remote_user, remote_key_content, remote_path, ssh_port)
    finally:
        try:
            os.unlink(key_file)
        except Exception:
            pass

    return tp


def _sync_model_scp(
    transfer_id: str,
    model_name: str,
    local_path: str,
    remote_host: str,
    remote_user: str,
    remote_key_content: str,
    remote_path: str,
    ssh_port: int = 22,
) -> TransferProgress:
    """SCP fallback for model transfer - syncs file by file."""
    from services.ssh_service import SSHService

    tp = get_transfer(transfer_id)
    if not tp:
        tp = TransferProgress(
            transfer_id=transfer_id,
            model_name=model_name,
            source_path=local_path,
            target_path=remote_path,
            status="syncing",
            started_at=time.time(),
        )

    tp.total_bytes = _get_dir_size(local_path)

    try:
        ssh = SSHService(host=remote_host, username=remote_user, key_content=remote_key_content, port=ssh_port)
        ssh.exec_command(f"mkdir -p {shlex.quote(remote_path)}")

        transferred = 0
        total_files = 0
        for dirpath, dirnames, filenames in os.walk(local_path):
            for f in filenames:
                total_files += 1

        file_count = 0
        for dirpath, dirnames, filenames in os.walk(local_path):
            rel_dir = os.path.relpath(dirpath, local_path)
            remote_dir = remote_path if rel_dir == "." else f"{remote_path}/{rel_dir}"

            ssh.exec_command(f"mkdir -p {shlex.quote(remote_dir)}")

            for f in filenames:
                local_file = os.path.join(dirpath, f)
                file_size = os.path.getsize(local_file)

                # Upload individual file via SFTP
                remote_file = f"{remote_dir}/{f}"
                ssh.upload_file(local_file, remote_file)

                transferred += file_size
                file_count += 1

                tp.transferred_bytes = transferred
                tp.percent = (transferred / tp.total_bytes * 100) if tp.total_bytes > 0 else 0
                tp.speed_bps = transferred / max(time.time() - tp.started_at, 0.1)
                set_transfer(transfer_id, tp)

                if tp.status == "cancelled":
                    ssh.close()
                    tp.error = "用户取消传输"
                    tp.finished_at = time.time()
                    set_transfer(transfer_id, tp)
                    return tp

        ssh.close()
        tp.status = "done"
        tp.percent = 100.0
        tp.finished_at = time.time()
        set_transfer(transfer_id, tp)
        logger.info(f"[Transfer {transfer_id}] 模型同步成功 (scp fallback, {file_count} files)")

    except Exception as e:
        tp.status = "failed"
        tp.error = str(e)
        tp.finished_at = time.time()
        set_transfer(transfer_id, tp)
        logger.error(f"[Transfer {transfer_id}] SCP 同步失败: {e}")
    finally:
        try:
            ssh.close()
        except Exception:
            pass

    return tp


def sync_key_files(
    local_key_path: str,
    remote_key_dir: str,
    remote_host: str,
    remote_user: str,
    remote_key_content: str,
    ssh_port: int = 22,
):
    """Sync key files to remote server."""
    from services.ssh_service import SSHService

    if not local_key_path or not os.path.exists(local_key_path):
        return

    ssh = SSHService(host=remote_host, username=remote_user, key_content=remote_key_content, port=ssh_port)
    try:
        ssh.exec_command(f"mkdir -p {shlex.quote(remote_key_dir)}")
        if os.path.isfile(local_key_path):
            ssh.upload_file(local_key_path, f"{remote_key_dir}/{os.path.basename(local_key_path)}")
        elif os.path.isdir(local_key_path):
            for item in os.listdir(local_key_path):
                item_path = os.path.join(local_key_path, item)
                if os.path.isfile(item_path):
                    ssh.upload_file(item_path, f"{remote_key_dir}/{item}")
        logger.info(f"Key 文件同步成功: {local_key_path} -> {remote_key_dir}")
    finally:
        ssh.close()
