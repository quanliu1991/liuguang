from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from database.models import Model
from pydantic import BaseModel
from typing import Optional
from datetime import datetime

from services.model_location_service import (
    sync_model_gpu_required,
    sync_model_path,
)


class ModelCreate(BaseModel):
    name: str
    # 多机路径时代 path 不再必填：位置由 ModelLocation 表达
    path: Optional[str] = None
    key_path: Optional[str] = None
    # 卡数不再必填：可由 weight_bytes + vram_overhead_gb 与服务器 gpu_memory_mi 自动估算
    gpu_required: Optional[int] = 1
    size: Optional[str] = None
    weight_bytes: Optional[int] = None
    vram_overhead_gb: Optional[int] = None
    vram_override_gb: Optional[int] = None


class ModelUpdate(BaseModel):
    name: Optional[str] = None
    path: Optional[str] = None
    key_path: Optional[str] = None
    gpu_required: Optional[int] = None
    size: Optional[str] = None
    weight_bytes: Optional[int] = None
    vram_overhead_gb: Optional[int] = None
    vram_override_gb: Optional[int] = None


class ModelResponse(BaseModel):
    id: int
    name: str
    # 多机路径时代 path 可为空
    path: Optional[str] = None
    key_path: Optional[str]
    gpu_required: int
    size: Optional[str]
    created_at: datetime

    class Config:
        from_attributes = True


def get_models(db: Session):
    return db.query(Model).all()


def get_model(db: Session, model_id: int):
    return db.query(Model).filter(Model.id == model_id).first()


def create_model(db: Session, data: ModelCreate):
    # 剥离 None，让 ORM/DB 默认值生效（避免显式 None 覆盖 default=1）
    payload = {k: v for k, v in data.model_dump().items() if v is not None}
    model = Model(**payload)
    db.add(model)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"模型名 '{data.name}' 已存在") from exc
    db.refresh(model)
    # 协同：path 已填但无 ModelLocation 时补一条占位记录
    sync_model_path(db, model.id)
    # 协同：weight 已填则按新参数重算 gpu_required（仅当用户没显式给 gpu_required；
    # Pydantic 给 gpu_required 默认值 1，需区分"用户没传"和"用户传了 1"）
    user_explicit_gpu = "gpu_required" in (data.model_fields_set or set())
    if data.weight_bytes is not None and not user_explicit_gpu:
        sync_model_gpu_required(db, model.id)
    # 上述协同会 commit 导致对象 expire，refresh 后 FastAPI 才能序列化非空响应
    db.refresh(model)
    return model


def update_model(db: Session, model_id: int, data: ModelUpdate):
    model = db.query(Model).filter(Model.id == model_id).first()
    if not model:
        return None
    updates = data.model_dump(exclude_unset=True)
    user_set_gpu_required = "gpu_required" in updates
    for key, value in updates.items():
        setattr(model, key, value)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"模型名 '{data.name}' 已存在") from exc
    db.refresh(model)
    # 协同：path 变了 → 同步 ModelLocation 占位记录
    if "path" in updates:
        sync_model_path(db, model_id)
    # 协同：vram/weight 变了且用户没显式改 gpu_required → 重算
    if not user_set_gpu_required and any(
        k in updates for k in ("weight_bytes", "vram_overhead_gb", "vram_override_gb")
    ):
        sync_model_gpu_required(db, model_id)
    db.refresh(model)  # 协同 commit 后 refresh，避免序列化为空
    return model


def delete_model(db: Session, model_id: int):
    """级联删除：Model + 其 ModelLocation + 引用 Deployment 置 failed。"""
    from services.model_location_service import cascade_delete_model

    return cascade_delete_model(db, model_id)
