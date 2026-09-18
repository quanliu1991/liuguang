from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from database.models import ImageVersion
from pydantic import BaseModel
from datetime import datetime
from typing import Optional


class ImageVersionCreate(BaseModel):
    name: str
    version: str
    image_url: str
    is_latest: bool = False


class ImageVersionUpdate(BaseModel):
    name: Optional[str] = None
    version: Optional[str] = None
    image_url: Optional[str] = None
    is_latest: Optional[bool] = None


class ImageVersionResponse(BaseModel):
    id: int
    name: str
    version: str
    image_url: str
    is_latest: int
    created_at: datetime

    class Config:
        from_attributes = True


def get_image_versions(db: Session):
    return db.query(ImageVersion).order_by(ImageVersion.created_at.desc()).all()


def get_image_version(db: Session, version_id: int):
    return db.query(ImageVersion).filter(ImageVersion.id == version_id).first()


def create_image_version(db: Session, data: ImageVersionCreate):
    if data.is_latest:
        # 只清同名镜像的 latest（每个 name 一个 latest），不能全局清零
        db.query(ImageVersion).filter(ImageVersion.name == data.name).update({ImageVersion.is_latest: 0})
    version = ImageVersion(**data.model_dump())
    db.add(version)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"镜像 '{data.name}:{data.version}' 已存在") from exc
    db.refresh(version)
    return version


def update_image_version(db: Session, version_id: int, data: ImageVersionUpdate):
    version = db.query(ImageVersion).filter(ImageVersion.id == version_id).first()
    if not version:
        return None
    if data.is_latest:
        # 只清同名镜像的 latest（不含自身），其他镜像名的 latest 不受影响
        db.query(ImageVersion).filter(
            ImageVersion.id != version_id,
            ImageVersion.name == (data.name if data.name is not None else version.name),
        ).update({ImageVersion.is_latest: 0})
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(version, key, value)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError(f"镜像 '{data.name}:{data.version}' 已存在") from exc
    db.refresh(version)
    return version


def delete_image_version(db: Session, version_id: int):
    version = db.query(ImageVersion).filter(ImageVersion.id == version_id).first()
    if not version:
        return False
    db.delete(version)
    db.commit()
    return True
