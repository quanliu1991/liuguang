"""镜像在各服务器上的分布登记与发现。"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.orm import Session

from database.models import ImageLocation, ImageVersion, Server
from services.deploy_service import (
    filter_runtime_images,
    image_is_present,
    image_ref_key,
)
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)


def list_locations(db: Session, image_id: int) -> list[ImageLocation]:
    return (
        db.query(ImageLocation)
        .filter(ImageLocation.image_id == image_id)
        .order_by(ImageLocation.id)
        .all()
    )


def location_to_dict(loc: ImageLocation, server: Server | None = None) -> dict[str, Any]:
    payload = {
        "id": loc.id,
        "image_id": loc.image_id,
        "server_id": loc.server_id,
        "image_ref": loc.image_ref,
        "source": loc.source,
        "size_bytes": loc.size_bytes,
        "verified": bool(loc.verified),
        "last_seen_at": loc.last_seen_at.isoformat() if loc.last_seen_at else None,
        "updated_at": loc.updated_at.isoformat() if loc.updated_at else None,
    }
    if server is not None:
        payload["server_name"] = server.name
        payload["server_ip"] = server.ip
    return payload


def upsert_location(
    db: Session,
    *,
    image_id: int,
    server_id: int,
    image_ref: str,
    source: str = "manual",
    size_bytes: Optional[int] = None,
    verified: bool = False,
) -> ImageLocation:
    loc = (
        db.query(ImageLocation)
        .filter(ImageLocation.image_id == image_id, ImageLocation.server_id == server_id)
        .first()
    )
    now = datetime.utcnow()
    if loc:
        loc.image_ref = image_ref
        loc.source = source
        if size_bytes is not None:
            loc.size_bytes = size_bytes
        loc.verified = 1 if verified else 0
        loc.last_seen_at = now
    else:
        loc = ImageLocation(
            image_id=image_id,
            server_id=server_id,
            image_ref=image_ref,
            source=source,
            size_bytes=size_bytes,
            verified=1 if verified else 0,
            last_seen_at=now,
        )
        db.add(loc)
    db.commit()
    db.refresh(loc)
    return loc


def delete_location(db: Session, image_id: int, location_id: int) -> bool:
    loc = (
        db.query(ImageLocation)
        .filter(ImageLocation.id == location_id, ImageLocation.image_id == image_id)
        .first()
    )
    if not loc:
        return False
    db.delete(loc)
    db.commit()
    return True


def cascade_delete_image(db: Session, image_id: int) -> bool:
    image = db.query(ImageVersion).filter(ImageVersion.id == image_id).first()
    if not image:
        return False
    db.query(ImageLocation).filter(ImageLocation.image_id == image_id).delete()
    db.delete(image)
    db.commit()
    return True


def find_image_for_ref(db: Session, image_ref: str) -> ImageVersion | None:
    """按完整引用或 name:tag 键匹配已登记镜像。"""
    wanted = (image_ref or "").strip()
    if not wanted:
        return None
    exact = db.query(ImageVersion).filter(ImageVersion.image_url == wanted).first()
    if exact:
        return exact
    key = image_ref_key(wanted)
    if not key:
        return None
    for image in db.query(ImageVersion).all():
        if image_ref_key(image.image_url) == key or image_ref_key(f"{image.name}:{image.version}") == key:
            return image
    return None


def ensure_image_version(db: Session, image_ref: str) -> ImageVersion | None:
    """按 docker 引用登记 ImageVersion（幂等）。"""
    from sqlalchemy.exc import IntegrityError

    if not image_ref or image_ref in ("unknown", ""):
        return None
    ref = image_ref.strip()
    if len(ref) == 12 and all(c in "0123456789abcdef" for c in ref.lower()):
        return None
    existing = find_image_for_ref(db, ref)
    if existing:
        return existing
    if "@" in ref:
        base, digest = ref.split("@", 1)
        name, version = base, digest[:50]
    elif ":" in ref.rsplit("/", 1)[-1]:
        name, _, version = ref.rpartition(":")
    else:
        name, version = ref, "latest"
    if not name:
        return None
    try:
        row = ImageVersion(name=name, version=version, image_url=ref, is_latest=0)
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        return find_image_for_ref(db, ref)
    except Exception as exc:
        db.rollback()
        logger.warning("登记镜像失败 %s: %s", ref, exc)
        return None


def register_ref_on_server(
    db: Session,
    server_id: int,
    image_ref: str,
    *,
    source: str = "scan",
    size_bytes: Optional[int] = None,
) -> ImageLocation | None:
    """容器扫描或现场探测时：确保镜像版本存在，并登记到该服务器。"""
    image = find_image_for_ref(db, image_ref) or ensure_image_version(db, image_ref)
    if not image:
        return None
    return upsert_location(
        db,
        image_id=image.id,
        server_id=server_id,
        image_ref=image_ref.strip(),
        source=source,
        size_bytes=size_bytes,
        verified=True,
    )


def _docker_images_with_size(server) -> tuple[list[tuple[str, int | None]], str | None]:
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=getattr(server, "ssh_key", None) or None,
            port=getattr(server, "ssh_port", None) or 22,
        )
        code, out, err = ssh.exec_command(
            "docker images --format '{{.Repository}}:{{.Tag}}\\t{{.Size}}'",
            timeout=30,
        )
    except Exception as exc:
        return [], str(exc)
    finally:
        if ssh:
            ssh.close()
    if code != 0:
        return [], ((err or out or "docker images 失败").strip())[:200]
    rows: list[tuple[str, int | None]] = []
    for line in (out or "").splitlines():
        parts = line.split("\t", 1)
        ref = parts[0].strip()
        if not ref or "<none>" in ref.lower():
            continue
        size = _parse_docker_size(parts[1].strip()) if len(parts) > 1 else None
        rows.append((ref, size))
    return rows, None


def _parse_docker_size(text: str) -> int | None:
    raw = (text or "").strip().upper().replace(" ", "")
    if not raw:
        return None
    try:
        if raw.endswith("GB"):
            return int(float(raw[:-2]) * 1_000_000_000)
        if raw.endswith("MB"):
            return int(float(raw[:-2]) * 1_000_000)
        if raw.endswith("KB"):
            return int(float(raw[:-2]) * 1_000)
        if raw.endswith("B"):
            return int(float(raw[:-1]))
    except ValueError:
        return None
    return None


def discover_image_on_servers(
    db: Session,
    *,
    image_id: int | None = None,
    image_url: str = "",
) -> dict[str, Any]:
    """在所有服务器上查找某镜像，命中即登记 ImageLocation。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    image = None
    if image_id is not None:
        image = db.query(ImageVersion).filter(ImageVersion.id == int(image_id)).first()
    elif image_url:
        image = find_image_for_ref(db, image_url)
    if not image:
        return {
            "image": None,
            "requested": image_url or image_id,
            "servers": [],
            "not_found": [],
            "errors": ["image not found"],
        }

    wanted = image.image_url
    image_pk = image.id
    servers = db.query(Server).order_by(Server.id).all()
    server_rows = [(s.id, s.name, s) for s in servers]

    def _probe(item: tuple[int, str, Server]):
        server_id, server_name, server = item
        rows, error = _docker_images_with_size(server)
        return server_id, server_name, rows, error

    hits: list[dict[str, Any]] = []
    not_found: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    # 各机 SSH 并行，避免串行拖过前端超时
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(server_rows)))) as pool:
        futures = [pool.submit(_probe, item) for item in server_rows]
        for fut in as_completed(futures):
            server_id, server_name, rows, error = fut.result()
            if error:
                errors.append({"server_id": server_id, "server_name": server_name, "error": error})
                continue
            refs = [ref for ref, _ in rows]
            if not image_is_present(wanted, refs):
                not_found.append({"server_id": server_id, "server_name": server_name})
                continue
            matched_ref = next(
                (ref for ref in refs if image_is_present(wanted, [ref])),
                wanted,
            )
            size = next((sz for ref, sz in rows if ref == matched_ref), None)
            loc = upsert_location(
                db,
                image_id=image_pk,
                server_id=server_id,
                image_ref=matched_ref,
                source="discovered",
                size_bytes=size,
                verified=True,
            )
            hits.append(
                {
                    "server_id": server_id,
                    "server_name": server_name,
                    "image_ref": loc.image_ref,
                    "size_bytes": loc.size_bytes,
                    "location_id": loc.id,
                }
            )
    hits.sort(key=lambda item: item["server_id"])
    not_found.sort(key=lambda item: item["server_id"])
    errors.sort(key=lambda item: item["server_id"])
    return {
        "image": {
            "id": image.id,
            "name": image.name,
            "version": image.version,
            "image_url": image.image_url,
        },
        "servers": hits,
        "not_found": not_found,
        "errors": errors,
    }


def discover_all_runtime_images(db: Session, server_id: int | None = None) -> dict[str, Any]:
    """扫描服务器上的 vLLM / hb-serve 镜像并登记到镜像库与分布表。"""
    query = db.query(Server).order_by(Server.id)
    if server_id is not None:
        query = query.filter(Server.id == int(server_id))
    servers = query.all()
    registered: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for server in servers:
        rows, error = _docker_images_with_size(server)
        if error:
            errors.append({"server_id": server.id, "server_name": server.name, "error": error})
            continue
        runtime_refs = filter_runtime_images("\n".join(ref for ref, _ in rows))
        size_by_ref = {ref: size for ref, size in rows}
        for ref in runtime_refs:
            loc = register_ref_on_server(
                db,
                server.id,
                ref,
                source="discovered",
                size_bytes=size_by_ref.get(ref),
            )
            if not loc:
                continue
            image = db.query(ImageVersion).filter(ImageVersion.id == loc.image_id).first()
            registered.append(
                {
                    "server_id": server.id,
                    "server_name": server.name,
                    "image_id": loc.image_id,
                    "image_name": image.name if image else None,
                    "image_version": image.version if image else None,
                    "image_ref": loc.image_ref,
                    "size_bytes": loc.size_bytes,
                }
            )
    return {"registered": registered, "errors": errors}


def server_has_image(db: Session, server_id: int, image_url: str) -> ImageLocation | None:
    image = find_image_for_ref(db, image_url)
    if not image:
        return None
    return (
        db.query(ImageLocation)
        .filter(
            ImageLocation.image_id == image.id,
            ImageLocation.server_id == server_id,
            ImageLocation.verified == 1,
        )
        .first()
    )


def list_locations_with_servers(db: Session, image_id: int) -> list[dict[str, Any]]:
    rows = (
        db.query(ImageLocation, Server)
        .join(Server, Server.id == ImageLocation.server_id)
        .filter(ImageLocation.image_id == image_id)
        .order_by(ImageLocation.id)
        .all()
    )
    return [location_to_dict(loc, server) for loc, server in rows]
