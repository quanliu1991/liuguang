"""Recipes 目录与外部资源下载任务的 API 路由。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from sqlalchemy.orm import Session

from database.models import SessionLocal
from services import recipes_service
from services import download_task_service

router = APIRouter(prefix="/api")


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# === Recipes ===

@router.get("/recipes")
def list_recipes(
    provider: Optional[str] = None,
    task: Optional[str] = None,
    search: Optional[str] = None,
    refresh: bool = False,
    db: Session = Depends(get_db),
):
    return recipes_service.list_recipes(db, provider=provider, task=task, search=search, refresh=refresh)


@router.get("/recipes/{slug:path}")
def get_recipe(slug: str, db: Session = Depends(get_db)):
    recipe = recipes_service.get_recipe(db, slug)
    if not recipe:
        raise HTTPException(404, f"recipe 不存在: {slug}（可在目录页刷新）")
    return recipe


@router.get("/recipes/{slug:path}/suggestion")
def get_recipe_suggestion(
    slug: str,
    server_id: int,
    variant: Optional[str] = None,
    features: Optional[str] = None,
    db: Session = Depends(get_db),
):
    feature_list = [f.strip() for f in features.split(",") if f.strip()] if features else None
    try:
        return recipes_service.build_deploy_suggestion(
            db, slug, server_id, variant=variant, features=feature_list
        )
    except ValueError as exc:
        message = str(exc)
        status = 404 if "不存在" in message else 400
        raise HTTPException(status, message) from exc


# === Download tasks ===

class DownloadTaskCreate(BaseModel):
    kind: str  # model | image
    server_id: int
    source_ref: str  # model: ModelScope repo id；image: 镜像引用
    dest_parent: Optional[str] = None


@router.post("/download-tasks")
def create_download_task(data: DownloadTaskCreate, db: Session = Depends(get_db)):
    try:
        if data.kind == "model":
            result = download_task_service.create_model_download(
                db, data.server_id, data.source_ref, dest_parent=data.dest_parent or ""
            )
        elif data.kind == "image":
            result = download_task_service.create_image_pull(db, data.server_id, data.source_ref)
        else:
            raise HTTPException(400, "kind 必须是 model 或 image")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "task": download_task_service.task_to_dict(result["task"]),
        "duplicated": result["duplicated"],
    }


@router.get("/download-tasks")
def list_download_tasks(
    server_id: Optional[int] = None,
    kind: Optional[str] = None,
    active_only: bool = False,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    return {"tasks": download_task_service.list_tasks(db, server_id=server_id, kind=kind, active_only=active_only, limit=limit)}


@router.get("/download-tasks/{task_id}")
def get_download_task(task_id: int, db: Session = Depends(get_db)):
    # 单查时顺带触发一次轮询，前端无需等后台周期
    result = download_task_service.poll_task(db, task_id)
    if not result:
        raise HTTPException(404, "download task not found")
    return result["task"]


@router.delete("/download-tasks/{task_id}")
def cancel_download_task(task_id: int, db: Session = Depends(get_db)):
    result = download_task_service.cancel_task(db, task_id)
    if not result:
        raise HTTPException(404, "download task not found")
    return result
