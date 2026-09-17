"""部署方案库（DeploymentSnapshot）：把 Deployment 的部署方式持久化保存。

设计要点：
- 部署删除时自动落库（delete_runtime_deployment 钩子），手动也可保存
- 方案与部署解耦：源部署被删后方案仍可读取，可一键实例化到其他服务器/GPU
- 实例化复用 deployment_clone_service.build_clone_payload（duck-typed source）
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database.models import Deployment, DeploymentSnapshot, Model, Server

logger = logging.getLogger(__name__)


def serialize_deployment(deploy: Deployment) -> dict[str, Any]:
    """从 Deployment 提取方案所需字段（复用 deployment_clone_service.parse_clone_spec）。"""
    # 局部导入避免循环依赖
    from services.deployment_clone_service import parse_clone_spec

    spec = parse_clone_spec(deploy)
    return {
        "image": spec["image"] or deploy.image,
        "model_id": deploy.model_id,
        "source_model_path": spec["model_path"],
        "port": spec["port"] or deploy.port,
        "gpu_count": spec["gpu_count"],
        "template_name": deploy.template_name or "",
        "service_type": deploy.service_type or "chat",
        "extra_env": spec["env"],
        "vllm_flags": spec["vllm_flags"],
        "vllm_command": spec.get("vllm_command") or [],
        "is_vllm_serve_style": 1 if spec.get("is_vllm_serve_style") else 0,
        "extra_volumes": spec.get("extra_volumes") or [],
        "source_deployment_id": deploy.id,
        "source_service_name": deploy.service_name,
        "source_server_id": deploy.server_id,
        "yaml_content": deploy.yaml_content or "",
    }


def save_snapshot(
    db: Session,
    deploy: Deployment,
    name: str = "",
    description: str = "",
) -> DeploymentSnapshot:
    """保存/更新方案。同名 + 同源服务名幂等 upsert。

    Args:
        deploy: 源部署
        name: 方案名，空则用源服务名
        description: 描述，空则保留已有

    Returns:
        保存后的 DeploymentSnapshot ORM 对象
    """
    data = serialize_deployment(deploy)
    final_name = (name or deploy.service_name or "").strip()
    if not final_name:
        raise ValueError("方案名不能为空（源服务名也为空）")

    existing = (
        db.query(DeploymentSnapshot)
        .filter(
            DeploymentSnapshot.name == final_name,
            DeploymentSnapshot.source_service_name == data["source_service_name"],
        )
        .first()
    )
    if existing:
        # 幂等更新：核心字段覆盖为最新值，description 留空则不覆盖
        existing.image = data["image"]
        existing.model_id = data["model_id"]
        existing.source_model_path = data["source_model_path"]
        existing.port = data["port"]
        existing.gpu_count = data["gpu_count"]
        existing.template_name = data["template_name"]
        existing.service_type = data["service_type"]
        existing.extra_env = json.dumps(data["extra_env"], ensure_ascii=False)
        existing.vllm_flags = json.dumps(data["vllm_flags"], ensure_ascii=False)
        existing.vllm_command = json.dumps(data.get("vllm_command") or [], ensure_ascii=False)
        existing.is_vllm_serve_style = int(data.get("is_vllm_serve_style") or 0)
        existing.extra_volumes = json.dumps(data.get("extra_volumes") or [], ensure_ascii=False)
        existing.source_deployment_id = data["source_deployment_id"]
        existing.source_server_id = data["source_server_id"]
        existing.yaml_content = data["yaml_content"]
        if description:
            existing.description = description
        db.commit()
        db.refresh(existing)
        return existing

    snap = DeploymentSnapshot(
        name=final_name,
        description=description or None,
        image=data["image"],
        model_id=data["model_id"],
        source_model_path=data["source_model_path"],
        port=data["port"],
        gpu_count=data["gpu_count"],
        template_name=data["template_name"],
        service_type=data["service_type"],
        extra_env=json.dumps(data["extra_env"], ensure_ascii=False),
        vllm_flags=json.dumps(data["vllm_flags"], ensure_ascii=False),
        vllm_command=json.dumps(data.get("vllm_command") or [], ensure_ascii=False),
        is_vllm_serve_style=int(data.get("is_vllm_serve_style") or 0),
        extra_volumes=json.dumps(data.get("extra_volumes") or [], ensure_ascii=False),
        source_deployment_id=data["source_deployment_id"],
        source_service_name=data["source_service_name"],
        source_server_id=data["source_server_id"],
        yaml_content=data["yaml_content"],
    )
    db.add(snap)
    try:
        db.commit()
    except IntegrityError:
        # 并发场景：另一事务已写入
        db.rollback()
        existing = (
            db.query(DeploymentSnapshot)
            .filter(
                DeploymentSnapshot.name == final_name,
                DeploymentSnapshot.source_service_name == data["source_service_name"],
            )
            .first()
        )
        if existing:
            return existing
        raise
    db.refresh(snap)
    return snap


def get_snapshot(db: Session, snapshot_id: int) -> Optional[DeploymentSnapshot]:
    return db.query(DeploymentSnapshot).filter(DeploymentSnapshot.id == int(snapshot_id)).first()


def delete_snapshot(db: Session, snapshot_id: int) -> bool:
    snap = get_snapshot(db, snapshot_id)
    if not snap:
        return False
    db.delete(snap)
    db.commit()
    return True


def _parse_json_field(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _parse_list_field(raw: Optional[str]) -> list[Any]:
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def snapshot_to_dict(snap: DeploymentSnapshot, db: Optional[Session] = None) -> dict[str, Any]:
    """给前端/Agent 用的 dict 形式，附带 model_name / source_server_name JOIN 字段。"""
    model_name = ""
    source_server_name = ""
    if db is not None:
        if snap.model_id:
            m = db.query(Model).filter(Model.id == snap.model_id).first()
            if m:
                model_name = m.name
        if snap.source_server_id:
            s = db.query(Server).filter(Server.id == snap.source_server_id).first()
            if s:
                source_server_name = s.name
    return {
        "id": snap.id,
        "name": snap.name,
        "description": snap.description or "",
        "image": snap.image,
        "model_id": snap.model_id,
        "model_name": model_name,
        "model_missing": bool(snap.model_id and not model_name) if db else False,
        "source_model_path": snap.source_model_path or "",
        "port": snap.port,
        "gpu_count": snap.gpu_count,
        "template_name": snap.template_name or "",
        "service_type": snap.service_type or "chat",
        "extra_env": _parse_json_field(snap.extra_env),
        "vllm_flags": _parse_json_field(snap.vllm_flags),
        "vllm_command": _parse_list_field(snap.vllm_command),
        "is_vllm_serve_style": bool(snap.is_vllm_serve_style),
        "extra_volumes": _parse_list_field(snap.extra_volumes),
        "source_deployment_id": snap.source_deployment_id,
        "source_service_name": snap.source_service_name or "",
        "source_server_id": snap.source_server_id,
        "source_server_name": source_server_name,
        "yaml_content": snap.yaml_content or "",
        "created_at": snap.created_at.isoformat() if snap.created_at else None,
        "updated_at": snap.updated_at.isoformat() if snap.updated_at else None,
    }


def list_snapshots(db: Session) -> list[dict[str, Any]]:
    """方案列表（含 model_name/server_name JOIN 信息）。按 created_at 倒序。"""
    snaps = (
        db.query(DeploymentSnapshot)
        .order_by(DeploymentSnapshot.created_at.desc())
        .all()
    )
    return [snapshot_to_dict(s, db) for s in snaps]
