"""vLLM Recipes 目录接入：拉取、解析、缓存与部署建议。

数据源：GitHub `vllm-project/recipes` 仓库 models/<org>/<Model>.yaml，
默认经 jsDelivr CDN（国内可达）拉取，可用 LIUGUANG_RECIPES_SOURCE 覆盖。

recipe YAML 结构（真实样例 DeepSeek-V3.yaml）：
  meta: title/slug/provider/description/tasks/hardware(机型→verified)
  model: model_id/min_vllm_version/parameter_count/context_length/base_args...
  features: tool_calling/reasoning 等（含 args）
  variants: default/fp4/... （precision/vram_minimum_gb/model_id）
  compatible_strategies: single_node_tp 等
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any, Optional

import requests
import yaml
from sqlalchemy.orm import Session

from database.models import RecipeCache, Server

logger = logging.getLogger(__name__)

# jsDelivr 对 GitHub 仓库的镜像规则：gh/<owner>/<repo>@<branch>/<path>
DEFAULT_RECIPES_SOURCE = "https://cdn.jsdelivr.net/gh/vllm-project/recipes@main/models/"
RECIPES_SOURCE = os.environ.get("LIUGUANG_RECIPES_SOURCE", DEFAULT_RECIPES_SOURCE).rstrip("/") + "/"
# jsDelivr 包级 data API：/v1/packages/gh/<owner>/<repo>@<branch>（不带子路径，子路径会 400）
RECIPES_SOURCE_API = (
    RECIPES_SOURCE
    .replace("cdn.jsdelivr.net/gh", "data.jsdelivr.com/v1/packages/gh")
    .rsplit("/models/", 1)[0]
)

# 目录刷新间隔：超过则首次访问时后台刷新
CATALOG_TTL = timedelta(hours=24)
HTTP_TIMEOUT = 20

# 镜像 mirror 默认值与 template_registry/vllm/embedding.meta.json 的 SWR 前缀一致
DEFAULT_VLLM_IMAGE_MIRROR = "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io"
VLLM_IMAGE_MIRROR = os.environ.get("LIUGUANG_VLLM_IMAGE_MIRROR", DEFAULT_VLLM_IMAGE_MIRROR).strip().rstrip("/")
# ModelScope 同名映射：HF model_id 直接当 ModelScope repo id（绝大多数热门模型同名存在）
MODEL_HUB = os.environ.get("LIUGUANG_MODEL_HUB", "modelscope").strip().lower()

# recipe.hardware 键 → 平台机型短名（match_gpu_memory 的键）对照
# recipe 用 h200/b200/mi300x 等；我们机器是 A800/L20/6000D 等
_HARDWARE_KEY_ALIASES = {
    "h100": "H100", "h200": "H200", "b200": "B200", "gb200": "B200",
    "mi300x": "MI300X", "mi325x": "MI325X", "mi350x": "MI350X", "mi355x": "MI355X",
    "a100": "A100", "h800": "H800", "a800": "A800", "l40s": "L40S", "l20": "L20",
    "h20": "H20", "3090": "3090", "4090": "4090", "4090d": "4090D",
}


def _http_get(url: str) -> requests.Response:
    resp = requests.get(url, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp


def _jsdelivr_models_tree() -> list | None:
    """jsDelivr data API 的 models/ 子树；失败返回 None（走 GitHub 兜底）。"""
    try:
        data = _http_get(RECIPES_SOURCE_API).json()
    except Exception as exc:
        logger.warning("jsDelivr data API 失败(%s)，改用 GitHub API 兜底", exc)
        return None
    top = data.get("files") or []
    models_entry = next((item for item in top if item.get("name") == "models" and item.get("type") == "directory"), None)
    return (models_entry or {}).get("files") or []


def _list_org_dirs() -> list[str]:
    """列出 models/ 下的 org 目录名。jsDelivr data API 与 GitHub API 各自适配。"""
    tree = _jsdelivr_models_tree()
    if tree is not None:
        return sorted(item["name"] for item in tree if item.get("type") == "directory")
    # GitHub contents API 兜底（分页取全）
    orgs: list[str] = []
    page = 1
    while True:
        gh_api = f"https://api.github.com/repos/vllm-project/recipes/contents/models?page={page}&per_page=100"
        data = _http_get(gh_api).json()
        if not data:
            break
        orgs.extend(item["name"] for item in data if item.get("type") == "dir")
        if len(data) < 100:
            break
        page += 1
    return sorted(set(orgs))


def _list_org_recipe_files(org: str) -> list[str]:
    tree = _jsdelivr_models_tree()
    if tree is not None:
        for entry in tree:
            if entry.get("type") == "directory" and entry.get("name") == org:
                return sorted(
                    item["name"] for item in entry.get("files", []) if item.get("name", "").endswith(".yaml")
                )
        return []
    org_files: list[str] = []
    page = 1
    while True:
        gh_api = f"https://api.github.com/repos/vllm-project/recipes/contents/models/{org}?page={page}&per_page=100"
        data = _http_get(gh_api).json()
        if not data:
            break
        org_files.extend(item["name"] for item in data if item.get("name", "").endswith(".yaml"))
        if len(data) < 100:
            break
        page += 1
    return sorted(org_files)


def _recipe_slug(org: str, filename: str) -> str:
    return f"{org}/{filename[:-5]}"  # 去 .yaml


def _json_default(value):
    """yaml 的 date/datetime → ISO 字符串，保证 payload 可 JSON 序列化。"""
    from datetime import date as _date, datetime as _dt

    if isinstance(value, (_date, _dt)):
        return value.isoformat()
    return str(value)


def parse_recipe_yaml(text: str, slug_hint: str = "") -> dict[str, Any] | None:
    """解析 recipe YAML；缺 meta/model 视为无效（目录里可能有非 recipe 文件）。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        logger.warning("recipe YAML 解析失败 %s: %s", slug_hint, exc)
        return None
    if not isinstance(data, dict):
        return None
    meta = data.get("meta") or {}
    model = data.get("model") or {}
    if not meta.get("slug") or not model.get("model_id"):
        return None
    return data


def _fetch_one(slug: str, url: str) -> tuple[str, str | None, str | None]:
    """(slug, yaml_text, error)；成功时 error=None。"""
    try:
        return slug, _http_get(url).text, None
    except Exception as exc:
        return slug, None, str(exc)


def refresh_catalog(db: Session, force: bool = False) -> dict[str, Any]:
    """全量刷新 recipe 目录进 RecipeCache（并发拉取，jsDelivr 单请求很快）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    newest = db.query(RecipeCache.fetched_at).order_by(RecipeCache.fetched_at.desc()).first()
    if (
        not force
        and newest
        and newest[0]
        and datetime.utcnow() - newest[0] < CATALOG_TTL
    ):
        return {"refreshed": False, "reason": "cache_fresh", "count": db.query(RecipeCache).count()}

    fetched = 0
    errors: list[str] = []
    seen_slugs: set[str] = set()
    targets: list[tuple[str, str]] = []  # (slug, url)
    for org in _list_org_dirs():
        try:
            files = _list_org_recipe_files(org)
        except Exception as exc:
            errors.append(f"{org}: {exc}")
            continue
        for fname in files:
            slug = _recipe_slug(org, fname)
            seen_slugs.add(slug)
            targets.append((slug, f"{RECIPES_SOURCE}{org}/{fname}"))

    # 并发拉全部 YAML（纯 CDN GET，8 并发已够快且不至于触发限流）
    results: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(_fetch_one, slug, url) for slug, url in targets]
        for fut in as_completed(futures):
            slug, text, err = fut.result()
            if err:
                errors.append(f"{slug}: {err}")
            elif text:
                results[slug] = text

    now = datetime.utcnow()
    for slug, text in results.items():
        parsed = parse_recipe_yaml(text, slug_hint=slug)
        if not parsed:
            continue
        meta = parsed.get("meta") or {}
        payload_text = json.dumps(parsed, ensure_ascii=False, default=_json_default)
        row = db.query(RecipeCache).filter(RecipeCache.slug == slug).first()
        if row:
            row.payload = payload_text
            row.provider = meta.get("provider")
            row.title = meta.get("title")
            row.fetched_at = now
        else:
            db.add(RecipeCache(
                slug=slug,
                provider=meta.get("provider"),
                title=meta.get("title"),
                payload=payload_text,
                fetched_at=now,
            ))
        fetched += 1
    db.commit()

    # 清掉上游已删除的 recipe
    if seen_slugs:
        for row in db.query(RecipeCache).all():
            if row.slug not in seen_slugs:
                db.delete(row)
        db.commit()
    logger.info("recipes 目录刷新完成: %s 条，错误 %s", fetched, len(errors))
    return {"refreshed": True, "count": fetched, "errors": errors[:20]}


def _row_to_brief(row: RecipeCache) -> dict[str, Any]:
    payload = json.loads(row.payload)
    meta = payload.get("meta") or {}
    model = payload.get("model") or {}
    variants = payload.get("variants") or {}
    best_vram = min(
        (v.get("vram_minimum_gb") for v in variants.values() if isinstance(v, dict) and v.get("vram_minimum_gb")),
        default=None,
    )
    return {
        "slug": row.slug,
        "provider": meta.get("provider"),
        "title": meta.get("title"),
        "description": (meta.get("description") or "")[:160],
        "tasks": meta.get("tasks") or [],
        "difficulty": meta.get("difficulty"),
        "parameter_count": model.get("parameter_count"),
        "min_vllm_version": model.get("min_vllm_version"),
        "context_length": model.get("context_length"),
        "min_vram_gb": best_vram,
        "hardware_verified": sorted((payload.get("meta") or {}).get("hardware", {}).keys()),
        "fetched_at": row.fetched_at.isoformat() if row.fetched_at else None,
    }


def list_recipes(
    db: Session,
    provider: Optional[str] = None,
    task: Optional[str] = None,
    search: Optional[str] = None,
    refresh: bool = False,
) -> dict[str, Any]:
    if refresh:
        try:
            refresh_catalog(db, force=True)
        except Exception as exc:
            logger.warning("手动刷新 recipes 失败: %s", exc)
            return {"recipes": [], "error": f"刷新失败: {exc}"}
    if db.query(RecipeCache).count() == 0:
        # 首次访问自动拉取（网络失败则返回空目录 + 错误说明）
        try:
            refresh_catalog(db, force=True)
        except Exception as exc:
            return {"recipes": [], "error": f"目录为空且拉取失败: {exc}"}

    query = db.query(RecipeCache)
    if provider:
        query = query.filter(RecipeCache.provider == provider)
    rows = query.order_by(RecipeCache.provider, RecipeCache.slug).all()
    briefs = [_row_to_brief(r) for r in rows]
    if task:
        briefs = [b for b in briefs if task in (b.get("tasks") or [])]
    if search:
        needle = search.lower()
        briefs = [
            b for b in briefs
            if needle in (b.get("title") or "").lower()
            or needle in (b.get("slug") or "").lower()
            or needle in (b.get("provider") or "").lower()
        ]
    return {
        "recipes": briefs,
        "providers": sorted({b["provider"] for b in briefs if b.get("provider")}),
    }


def get_recipe(db: Session, slug: str) -> dict[str, Any] | None:
    row = db.query(RecipeCache).filter(RecipeCache.slug == slug.strip()).first()
    if not row:
        return None
    payload = json.loads(row.payload)
    return {"slug": row.slug, **payload}


def _version_to_tag(version: str | None) -> str:
    """min_vllm_version → 镜像 tag。'0.12.0' → 'v0.12.0'；空 → 'latest'。"""
    v = (version or "").strip()
    if not v:
        return "latest"
    if not v.lower().startswith("v"):
        v = f"v{v}"
    return v


def _model_source_for(model_id: str) -> dict[str, str]:
    """HF model_id → 下载源（ModelScope 优先同名，hf-mirror 备选）。"""
    mid = (model_id or "").strip()
    if MODEL_HUB == "hf-mirror":
        return {
            "hub": "hf-mirror",
            "repo_id": mid,
            "url": f"https://hf-mirror.com/{mid}",
        }
    return {
        "hub": "modelscope",
        "repo_id": mid,
        "url": f"https://www.modelscope.cn/models/{mid}",
        "note": "ModelScope 同名仓库不存在时可在下载时改用 hf-mirror",
    }


def build_deploy_suggestion(
    db: Session,
    slug: str,
    server_id: int,
    variant: Optional[str] = None,
    features: Optional[list[str]] = None,
) -> dict[str, Any]:
    """规则引擎：recipe + 目标服务器 → 确定性部署建议（AI 适配的基线与兜底）。"""
    import math

    from services.model_location_service import match_gpu_memory

    recipe = get_recipe(db, slug)
    if not recipe:
        raise ValueError(f"recipe 不存在: {slug}")
    server = db.query(Server).filter(Server.id == int(server_id)).first()
    if not server:
        raise ValueError("server_not_found")

    meta = recipe.get("meta") or {}
    model_info = recipe.get("model") or {}
    variants = recipe.get("variants") or {}
    recipe_features = recipe.get("features") or {}

    chosen_variant_key = variant or "default"
    if chosen_variant_key not in variants and "default" in variants:
        chosen_variant_key = "default"
    chosen = variants.get(chosen_variant_key) or {}

    # --- 镜像 ---
    image_tag = _version_to_tag(model_info.get("min_vllm_version"))
    image_ref = f"{VLLM_IMAGE_MIRROR}/vllm/vllm-openai:{image_tag}" if VLLM_IMAGE_MIRROR else f"vllm/vllm-openai:{image_tag}"

    # --- GPU 数（按目标机型实际显存换算） ---
    vram_min_gb = chosen.get("vram_minimum_gb") or 0
    gpu_mem_mi = match_gpu_memory(server.gpu_name, server.gpu_memory_mi)
    gpu_mem_gb = (gpu_mem_mi / 1024.0) if gpu_mem_mi else None
    overhead_gb = 15  # 与 model_location_service.DEFAULT_VRAM_OVERHEAD_GB 对齐
    cards: Optional[int] = None
    cards_reason = ""
    if not vram_min_gb:
        cards_reason = "variant 未提供 vram_minimum_gb，无法自动换算"
    elif not gpu_mem_gb:
        cards_reason = f"服务器 {server.name} 显存未知（gpu_name={server.gpu_name}），无法换算"
    else:
        cards = int(math.ceil((vram_min_gb + overhead_gb) / gpu_mem_gb))
        if cards > 8:
            cards_reason = f"换算需 {cards} 张，超出单机常见规模，建议换低精度 variant 或更大显存机型"

    # --- vLLM 参数组装 ---
    vllm_args: list[str] = list(model_info.get("base_args") or [])
    selected_features = [f for f in (features or []) if f in recipe_features]
    for feat_key in selected_features:
        feat = recipe_features.get(feat_key) or {}
        vllm_args.extend(feat.get("args") or [])
    if cards and cards > 1:
        vllm_args.append(f"--tensor-parallel-size={cards}")

    # --- hardware_gaps：目标机型是否在官方验证列表 ---
    verified_hw = {k.lower(): v for k, v in (meta.get("hardware") or {}).items()}
    server_gpu_short = (server.gpu_name or "").lower()
    matched_hw = None
    for key in verified_hw:
        alias = _HARDWARE_KEY_ALIASES.get(key, key.upper())
        if alias.lower() in server_gpu_short or key in server_gpu_short:
            matched_hw = key
            break
    hardware_gaps: list[str] = []
    if not verified_hw:
        hardware_gaps.append("recipe 未提供硬件验证列表，卡数为平台换算值")
    elif matched_hw is None:
        listed = ", ".join(sorted(verified_hw))
        hardware_gaps.append(
            f"官方仅在以下硬件验证: {listed}；目标机型 {server.gpu_name or '未知'} 不在其中，"
            "卡数/flags 为平台换算，建议使用 AI 适配或小规模验证后扩大"
        )

    model_name = (chosen.get("model_id") or model_info.get("model_id") or "").rsplit("/", 1)[-1]

    return {
        "slug": slug,
        "server_id": server.id,
        "server_name": server.name,
        "gpu_name": server.gpu_name,
        "gpu_memory_gb": round(gpu_mem_gb, 1) if gpu_mem_gb else None,
        "gpu_count_total": server.gpu_count,
        "variant": chosen_variant_key,
        "variant_description": chosen.get("description"),
        "precision": chosen.get("precision"),
        "image": image_ref,
        "image_tag": image_tag,
        "model_source": _model_source_for(chosen.get("model_id") or model_info.get("model_id") or ""),
        "model_name": model_name,
        "cards": cards,
        "cards_basis": (
            (
                f"ceil(({vram_min_gb}GB vram_min + {overhead_gb}GB overhead) / {round(gpu_mem_gb, 1)}GB 单卡)"
                + (f"；注意: {cards_reason}" if cards_reason else "")
            )
            if cards
            else cards_reason
        ),
        "vllm_args": vllm_args,
        "selected_features": selected_features,
        "available_features": sorted(recipe_features.keys()),
        "compatible_strategies": recipe.get("compatible_strategies") or [],
        "hardware_gaps": hardware_gaps,
        "context_length": model_info.get("context_length"),
        "min_vllm_version": model_info.get("min_vllm_version"),
    }
