"""ModelLocation 与 GPU 估算服务。

提供模型在多台服务器上的路径登记（CRUD）、按名称发现、按 ID 探测，
以及基于权重字节数与 GPU 显存的卡数估算。
"""
import logging
import math
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from database.models import Model, ModelLocation, Server
from services.ssh_service import SSHService
from services.deploy_service import REMOTE_MODEL_SEARCH_DIRS

logger = logging.getLogger(__name__)

DEFAULT_VRAM_OVERHEAD_GB = 15
BYTES_PER_GB = 1_000_000_000


def _ssh_for(server) -> SSHService:
    return SSHService(
        host=server.ip,
        username=server.ssh_user,
        key_content=server.ssh_key,
        port=getattr(server, "ssh_port", 22) or 22,
    )


def list_locations(db: Session, model_id: int):
    return (
        db.query(ModelLocation)
        .filter(ModelLocation.model_id == model_id)
        .order_by(ModelLocation.id)
        .all()
    )


def upsert_location(
    db: Session,
    model_id: int,
    server_id: int,
    path: str,
    source: str = "manual",
    size_bytes: Optional[int] = None,
    verified: bool = False,
) -> ModelLocation:
    """登记 (model_id, server_id) 的路径；存在则更新，否则新建。"""
    loc = (
        db.query(ModelLocation)
        .filter(ModelLocation.model_id == model_id, ModelLocation.server_id == server_id)
        .first()
    )
    now = datetime.utcnow()
    if loc:
        loc.path = path
        loc.source = source
        if size_bytes is not None:
            loc.size_bytes = size_bytes
        loc.verified = 1 if verified else 0
        loc.last_seen_at = now
    else:
        loc = ModelLocation(
            model_id=model_id,
            server_id=server_id,
            path=path,
            source=source,
            size_bytes=size_bytes,
            verified=1 if verified else 0,
            last_seen_at=now,
        )
        db.add(loc)
    db.commit()
    db.refresh(loc)
    return loc


def delete_location(db: Session, model_id: int, location_id: int) -> bool:
    loc = (
        db.query(ModelLocation)
        .filter(ModelLocation.id == location_id, ModelLocation.model_id == model_id)
        .first()
    )
    if not loc:
        return False
    db.delete(loc)
    db.commit()
    return True


def lookup_locations_by_name(db: Session, name: str):
    """按模型名（模糊）查找 Model 与其登记的 locations。"""
    model = db.query(Model).filter(Model.name == name).first()
    if not model:
        return None, []
    return model, list_locations(db, model.id)


def _measure_remote_path(ssh: SSHService, path: str) -> Optional[int]:
    """返回远端目录/文件大小（字节）；失败返回 None。"""
    exit_code, out, _ = ssh.exec_command(f"du -sb {path} 2>/dev/null | head -1 | awk '{{print $1}}'")
    if exit_code != 0 or not out.strip():
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def discover_on_server(db: Session, model_id: int, server_id: int) -> dict:
    """在指定服务器常见目录下搜索模型名，命中则登记为 discovered location。"""
    model = db.query(Model).get(model_id)
    server = db.query(Server).get(server_id)
    if not model:
        return {"found": False, "error": "model_not_found"}
    if not server:
        return {"found": False, "error": "server_not_found"}

    ssh = None
    try:
        ssh = _ssh_for(server)
        model_name = model.name
        candidate_dirs = list(REMOTE_MODEL_SEARCH_DIRS) + [model.path.rstrip("/").split("/")[-1]]
        for base in candidate_dirs:
            target = f"{base.rstrip('/')}/{model_name}"
            exit_code, _, _ = ssh.exec_command(f"test -d {target}")
            if exit_code == 0:
                size_bytes = _measure_remote_path(ssh, target)
                loc = upsert_location(
                    db,
                    model_id=model.id,
                    server_id=server.id,
                    path=target,
                    source="discovered",
                    size_bytes=size_bytes,
                    verified=True,
                )
                return {"found": True, "location": loc, "path": target}
        return {"found": False}
    except Exception as exc:
        logger.warning("discover_on_server 失败: %s", exc)
        return {"found": False, "error": str(exc)}
    finally:
        if ssh:
            ssh.close()


def discover_by_name(db: Session, name: str) -> dict:
    """在所有服务器上按模型名搜索，命中即登记。"""
    servers = db.query(Server).all()
    hits = []
    errors = []
    for server in servers:
        ssh = None
        try:
            ssh = _ssh_for(server)
            for base in REMOTE_MODEL_SEARCH_DIRS:
                target = f"{base.rstrip('/')}/{name}"
                exit_code, _, _ = ssh.exec_command(f"test -d {target}")
                if exit_code == 0:
                    hits.append(
                        {
                            "server_id": server.id,
                            "server_ip": server.ip,
                            "server_name": server.name,
                            "path": target,
                        }
                    )
                    break
        except Exception as exc:
            errors.append({"server_id": server.id, "server_ip": server.ip, "error": str(exc)})
        finally:
            if ssh:
                ssh.close()
    return {"name": name, "servers": hits, "errors": errors}


def patch_vram(
    db: Session,
    model_id: int,
    weight_bytes: Optional[int] = None,
    vram_overhead_gb: Optional[int] = None,
    vram_override_gb: Optional[int] = None,
) -> Model:
    model = db.query(Model).get(model_id)
    if not model:
        raise ValueError("model_not_found")
    if weight_bytes is not None:
        model.weight_bytes = weight_bytes
    if vram_overhead_gb is not None:
        model.vram_overhead_gb = vram_overhead_gb
    if vram_override_gb is not None:
        model.vram_override_gb = vram_override_gb
    db.commit()
    db.refresh(model)
    return model


def estimate_gpus(model: Model, server: Server) -> dict:
    """按公式估算：needed = override OR (weight/1e9 + overhead)；cards = ceil(needed / 单卡显存 GiB)。"""
    if model.vram_override_gb:
        needed_gb = float(model.vram_override_gb)
        basis = "override"
    else:
        weight_gb = (model.weight_bytes or 0) / BYTES_PER_GB
        overhead = model.vram_overhead_gb or DEFAULT_VRAM_OVERHEAD_GB
        needed_gb = weight_gb + overhead
        basis = "weight+overhead"

    gpu_memory_gb = None
    if server.gpu_memory_mi:
        gpu_memory_gb = server.gpu_memory_mi / 1024.0

    if not gpu_memory_gb:
        return {
            "model_id": model.id,
            "server_id": server.id,
            "needed_vram_gb": round(needed_gb, 2),
            "basis": basis,
            "cards": None,
            "gpu_memory_gb": None,
            "fallback_to_field": model.gpu_required,
            "reason": "server_gpu_memory_unknown",
        }

    cards = int(math.ceil(needed_gb / gpu_memory_gb))
    return {
        "model_id": model.id,
        "server_id": server.id,
        "needed_vram_gb": round(needed_gb, 2),
        "basis": basis,
        "cards": cards,
        "gpu_memory_gb": round(gpu_memory_gb, 2),
        "gpu_name": server.gpu_name,
    }
