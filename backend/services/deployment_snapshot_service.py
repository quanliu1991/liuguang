"""部署方案库（DeploymentSnapshot）：把 Deployment 的部署方式持久化保存。

设计要点：
- 部署删除时自动落库（delete_runtime_deployment 钩子），手动也可保存
- 方案与部署解耦：源部署被删后方案仍可读取，可一键实例化到其他服务器/GPU
- 实例化复用 deployment_clone_service.build_clone_payload（duck-typed source）
- 内容指纹去重：同一部署方式（镜像+模型+vLLM 参数+挂载+env）多次部署/删除
  只保留一条方案。端口/服务名/GPU 等实例属性不参与指纹；密钥类 env 也不参与。
  "降级行"（从方案实例化、未经容器扫描的部署，解析不出 vLLM 参数）按
  服务名谱系（-from-plan/-clone/-N 后缀）+ 粗键吸附进内容完整的方案。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database.models import Deployment, DeploymentSnapshot, Model, Server
from services.deploy_service import image_ref_key

logger = logging.getLogger(__name__)

# 指纹中排除的 extra_env 键标记（实例属性/敏感项，大小写不敏感子串匹配）
_ENV_FP_EXCLUDE_MARKERS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD")
_ENV_FP_EXCLUDE_SUFFIX = "_KEY"

# 服务名谱系后缀：-from-plan / -clone / -<数字> 是“同一方案多实例”的命名痕迹
_LINEAGE_SUFFIX_PLAN = re.compile(r"^(.+?)-(from-plan|clone)$")
_LINEAGE_SUFFIX_NUM = re.compile(r"^(.+)-(\d+)$")


def _normalize_token_path(token: str) -> str:
    """指纹用路径归一：取 basename，横线/下划线等价，小写。

    同一模型挂到不同服务器/容器路径（/opt/models/X 与 /workspace/X）指纹相同。
    """
    base = (token or "").rstrip("/").rsplit("/", 1)[-1]
    return base.replace("-", "_").lower()


def _sorted_dict(d: dict) -> dict:
    return {str(k): d[k] for k in sorted(d)}


def _fingerprint_env(env: dict) -> dict:
    """extra_env 参与指纹的部分：先剔除镜像/K8s 噪声（与保存方案同口径），
    再剔除密钥类键（换 key 不算换方案）。"""
    from services.deployment_clone_service import filter_noise_env

    cleaned = filter_noise_env({str(k): v for k, v in (env or {}).items()})
    out: dict[str, Any] = {}
    for k, v in cleaned.items():
        ku = str(k).upper()
        if any(marker in ku for marker in _ENV_FP_EXCLUDE_MARKERS) or ku.endswith(_ENV_FP_EXCLUDE_SUFFIX):
            continue
        out[str(k)] = v
    return out


def _fingerprint_command(tokens: list) -> list[str]:
    """vLLM 参数指纹化：剔除端口/host（实例属性），模型路径归一为 basename。

    保持 token 顺序不变——多值 flag（如 --cudagraph-capture-sizes 1 2 4）排序会
    打乱 flag 与取值的配对。
    """
    src = [str(t) for t in (tokens or [])]
    out: list[str] = []
    skip_value_flags = {"--port", "--host"}
    path_flags = {"--model", "--chat-template"}
    i = 0
    while i < len(src):
        tok = src[i]
        if tok in skip_value_flags:
            i += 2 if (i + 1 < len(src) and not src[i + 1].startswith("--")) else 1
            continue
        if tok.startswith("--port=") or tok.startswith("--host="):
            i += 1
            continue
        # vllm serve 风格：第一个位置参数是模型路径
        if i == 0 and tok.startswith("/") and not tok.startswith("--"):
            out.append(_normalize_token_path(tok))
            i += 1
            continue
        if tok in path_flags and i + 1 < len(src) and src[i + 1].startswith("/"):
            out.append(tok)
            out.append(_normalize_token_path(src[i + 1]))
            i += 2
            continue
        out.append(tok)
        i += 1
    return out


def _model_key(data: dict[str, Any]) -> str:
    if data.get("model_id"):
        return f"id:{int(data['model_id'])}"
    return f"path:{_normalize_token_path(data.get('source_model_path') or '')}"


def compute_fingerprint(data: dict[str, Any]) -> str:
    """内容指纹：同一部署方式恒定，实例属性（端口/服务名/GPU/密钥）除外。"""
    payload = json.dumps(
        {
            "image": image_ref_key(data.get("image") or ""),
            "model": _model_key(data),
            "service_type": (data.get("service_type") or "chat").strip().lower(),
            "serve_style": int(bool(data.get("is_vllm_serve_style"))),
            "vllm_flags": _sorted_dict(data.get("vllm_flags") or {}),
            "vllm_command": _fingerprint_command(data.get("vllm_command") or []),
            "extra_volumes": sorted(str(v) for v in (data.get("extra_volumes") or [])),
            "extra_env": _sorted_dict(_fingerprint_env(data.get("extra_env") or {})),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def is_content_degraded(data: dict[str, Any]) -> bool:
    """降级内容：解析不出任何 vLLM 参数（从方案实例化且未经容器扫描的部署）。"""
    return not (data.get("vllm_command") or []) and not (data.get("vllm_flags") or {}) and not (data.get("extra_volumes") or [])


def _coarse_key(data: dict[str, Any]) -> tuple[str, str, str]:
    """粗键（镜像+模型+服务类型）：降级行吸附的兜底匹配粒度。"""
    return (
        image_ref_key(data.get("image") or ""),
        _model_key(data),
        (data.get("service_type") or "chat").strip().lower(),
    )


def lineage_names(*raw: Optional[str]) -> set[str]:
    """服务名谱系：反复剥离 -from-plan/-clone/-<数字> 后缀的全集。

    vllm-bi-2-from-plan → {vllm-bi-2-from-plan, vllm-bi-2, vllm-bi}
    注意 -v4 这类“字母+数字”后缀不会剥离（只剥纯数字），避免 hn-chat-v4 → hn-chat 过度归并。
    """
    names: set[str] = set()
    for item in raw:
        name = (item or "").strip()
        while len(name) > 1:
            names.add(name)
            m = _LINEAGE_SUFFIX_PLAN.match(name)
            if m:
                name = m.group(1)
                continue
            m = _LINEAGE_SUFFIX_NUM.match(name)
            if m:
                name = m.group(1)
                continue
            break
    return names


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
        "visibility": getattr(deploy, "visibility", None) or "internal",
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


def _row_to_data(row: DeploymentSnapshot) -> dict[str, Any]:
    """持久化行 → 与 serialize_deployment 同构的 dict（算指纹用）。"""
    return {
        "image": row.image or "",
        "model_id": row.model_id,
        "source_model_path": row.source_model_path or "",
        "service_type": row.service_type or "chat",
        "is_vllm_serve_style": int(row.is_vllm_serve_style or 0),
        "vllm_flags": _parse_json_field(row.vllm_flags),
        "vllm_command": _parse_list_field(row.vllm_command),
        "extra_volumes": _parse_list_field(row.extra_volumes),
        "extra_env": _parse_json_field(row.extra_env),
    }


def _find_by_fingerprint(db: Session, fp: str) -> Optional[DeploymentSnapshot]:
    return (
        db.query(DeploymentSnapshot)
        .filter(DeploymentSnapshot.content_fingerprint == fp)
        .first()
    )


def _match_degraded(
    db: Session,
    data: dict[str, Any],
    incoming_names: set[str],
) -> Optional[DeploymentSnapshot]:
    """降级内容吸附：谱系名 + 粗键匹配已有方案。

    优先吸附到内容完整的方案（非降级行），其次最近更新的降级行。
    """
    coarse = _coarse_key(data)
    best: Optional[DeploymentSnapshot] = None
    best_key: Optional[tuple] = None
    for row in db.query(DeploymentSnapshot).all():
        row_data = _row_to_data(row)
        if _coarse_key(row_data) != coarse:
            continue
        if not (incoming_names & lineage_names(row.name, row.source_service_name)):
            continue
        key = (0 if not is_content_degraded(row_data) else 1, row.updated_at or datetime.min)
        if best is None or key > best_key:
            best, best_key = row, key
    return best


def _upgrade_degraded(
    db: Session,
    data: dict[str, Any],
    incoming_names: set[str],
) -> Optional[DeploymentSnapshot]:
    """完整内容升级降级行：唯一同粗键的降级方案用本次内容补全。"""
    coarse = _coarse_key(data)
    candidates: list[tuple[DeploymentSnapshot, set[str]]] = []
    for row in db.query(DeploymentSnapshot).all():
        row_data = _row_to_data(row)
        if _coarse_key(row_data) != coarse or not is_content_degraded(row_data):
            continue
        candidates.append((row, lineage_names(row.name, row.source_service_name)))
    if not candidates:
        return None
    # 谱系命中优先；否则仅在唯一候选时升级（多行歧义留给启动合并）
    for row, row_names in candidates:
        if incoming_names & row_names:
            return row
    if len(candidates) == 1:
        return candidates[0][0]
    return None


def _apply_snapshot_update(
    db: Session,
    target: DeploymentSnapshot,
    data: dict[str, Any],
    name: str,
    description: str,
    fp: str,
    degraded: bool,
) -> DeploymentSnapshot:
    """按指纹命中更新已有方案。降级内容只刷新溯源字段，不覆盖方案内容。"""
    explicit_name = (name or "").strip()
    if explicit_name and explicit_name != target.name:
        prospective_source = (data.get("source_service_name") or "").strip() or target.source_service_name or ""
        clash = (
            db.query(DeploymentSnapshot)
            .filter(
                DeploymentSnapshot.name == explicit_name,
                DeploymentSnapshot.source_service_name == prospective_source,
                DeploymentSnapshot.id != target.id,
            )
            .first()
        )
        if not clash:
            target.name = explicit_name

    # 溯源字段始终指向最近一次实例
    target.source_deployment_id = data.get("source_deployment_id")
    target.source_server_id = data.get("source_server_id")
    new_source = (data.get("source_service_name") or "").strip()
    if new_source and new_source != (target.source_service_name or ""):
        clash = (
            db.query(DeploymentSnapshot)
            .filter(
                DeploymentSnapshot.name == target.name,
                DeploymentSnapshot.source_service_name == new_source,
                DeploymentSnapshot.id != target.id,
            )
            .first()
        )
        if not clash:
            target.source_service_name = new_source

    if not degraded:
        target.image = data["image"]
        target.model_id = data["model_id"]
        target.source_model_path = data["source_model_path"]
        target.port = data["port"]
        target.gpu_count = data["gpu_count"]
        target.template_name = data["template_name"]
        target.service_type = data["service_type"]
        target.extra_env = json.dumps(data["extra_env"], ensure_ascii=False)
        target.vllm_flags = json.dumps(data["vllm_flags"], ensure_ascii=False)
        target.vllm_command = json.dumps(data.get("vllm_command") or [], ensure_ascii=False)
        target.is_vllm_serve_style = int(data.get("is_vllm_serve_style") or 0)
        target.extra_volumes = json.dumps(data.get("extra_volumes") or [], ensure_ascii=False)
        target.yaml_content = data["yaml_content"]
        target.content_fingerprint = fp
    if description:
        target.description = description
    db.commit()
    db.refresh(target)
    return target


def save_snapshot(
    db: Session,
    deploy: Deployment,
    name: str = "",
    description: str = "",
) -> DeploymentSnapshot:
    """保存/更新方案。内容指纹优先去重：同一部署方式只保留一条。

    匹配顺序：
    1. 内容指纹命中 → 更新该方案（保名；显式传 name 才改名）
    2. 降级内容（解析不出 vLLM 参数）→ 谱系名+粗键吸附已有方案，只刷新溯源字段
    3. 旧的 (name, source_service_name) 幂等（同部署重复保存）
    4. 完整内容 + 唯一同粗键降级行 → 用本次内容补全该降级行
    5. 都没有 → 新建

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

    fp = compute_fingerprint(data)
    degraded = is_content_degraded(data)
    incoming_names = lineage_names(final_name, data.get("source_service_name"))

    target = _find_by_fingerprint(db, fp)
    if not target and degraded:
        target = _match_degraded(db, data, incoming_names)
    if not target:
        target = (
            db.query(DeploymentSnapshot)
            .filter(
                DeploymentSnapshot.name == final_name,
                DeploymentSnapshot.source_service_name == data["source_service_name"],
            )
            .first()
        )
    if not target and not degraded:
        target = _upgrade_degraded(db, data, incoming_names)

    if target:
        return _apply_snapshot_update(db, target, data, name, description, fp, degraded)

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
        visibility=data.get("visibility") or "internal",
        extra_env=json.dumps(data["extra_env"], ensure_ascii=False),
        vllm_flags=json.dumps(data["vllm_flags"], ensure_ascii=False),
        vllm_command=json.dumps(data.get("vllm_command") or [], ensure_ascii=False),
        is_vllm_serve_style=int(data.get("is_vllm_serve_style") or 0),
        extra_volumes=json.dumps(data.get("extra_volumes") or [], ensure_ascii=False),
        source_deployment_id=data["source_deployment_id"],
        source_service_name=data["source_service_name"],
        source_server_id=data["source_server_id"],
        yaml_content=data["yaml_content"],
        content_fingerprint=fp,
    )
    db.add(snap)
    try:
        db.commit()
    except IntegrityError:
        # 并发场景：另一事务已写入
        db.rollback()
        existing = _find_by_fingerprint(db, fp)
        if not existing:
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
        "visibility": getattr(snap, "visibility", None) or "internal",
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


# ====== 存量指纹回填与重复合并（init_db 启动时调用，幂等） ======

def backfill_fingerprints(db: Session) -> int:
    """给历史行补算内容指纹。返回补算条数。

    显式回写原 updated_at：ORM UPDATE 会触发该列的 onupdate，
    刷成当前时刻会破坏 merge 时"内容取最新"的排序依据。
    """
    patched = 0
    for row in db.query(DeploymentSnapshot).all():
        if row.content_fingerprint:
            continue
        original_updated_at = row.updated_at
        row.content_fingerprint = compute_fingerprint(_row_to_data(row))
        row.updated_at = original_updated_at
        patched += 1
    if patched:
        db.commit()
    return patched


def merge_duplicate_snapshots(db: Session) -> dict[str, int]:
    """按指纹合并存量重复方案。

    分组（union-find）：
    A. 指纹完全相同 → 同组
    B. 降级行：谱系名 + 粗键吸附到已有组（多为 -from-plan/-N 再实例化产物）
    C. 降级行之间粗键相同 → 同组

    组内保留规则（用户确认）：
    - 保留者：手动命名（name ≠ source_service_name）中最早创建的；否则最早创建的
    - 内容字段：取 updated_at 最新的非降级行（全降级则最新行），避免空内容覆盖完整内容
    - description：保留者非空则保留，否则继承组内最新非空值
    """
    rows = db.query(DeploymentSnapshot).all()
    result = {"merged_groups": 0, "deleted_rows": 0, "final_count": len(rows)}
    if len(rows) < 2:
        return result

    infos = []
    for row in rows:
        data = _row_to_data(row)
        infos.append({
            "row": row,
            "fp": compute_fingerprint(data),
            "coarse": _coarse_key(data),
            "degraded": is_content_degraded(data),
            "names": lineage_names(row.name, row.source_service_name),
        })

    parent = list(range(len(infos)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # A. 指纹相同
    by_fp: dict[str, list[int]] = {}
    for i, inf in enumerate(infos):
        by_fp.setdefault(inf["fp"], []).append(i)
    for idxs in by_fp.values():
        for j in idxs[1:]:
            union(idxs[0], j)

    # B. 降级行谱系吸附
    for i, inf in enumerate(infos):
        if not inf["degraded"]:
            continue
        candidates = [
            j for j, other in enumerate(infos)
            if j != i and other["coarse"] == inf["coarse"] and (inf["names"] & other["names"])
        ]
        if not candidates:
            continue
        non_degraded = [j for j in candidates if not infos[j]["degraded"]]
        pool = non_degraded or candidates
        union(i, max(pool, key=lambda j: infos[j]["row"].updated_at or datetime.min))

    # C. 降级行之间按粗键合并
    degraded_by_coarse: dict[tuple, list[int]] = {}
    for i, inf in enumerate(infos):
        if inf["degraded"]:
            degraded_by_coarse.setdefault(inf["coarse"], []).append(i)
    for idxs in degraded_by_coarse.values():
        for j in idxs[1:]:
            union(idxs[0], j)

    groups: dict[int, list[int]] = {}
    for i in range(len(infos)):
        groups.setdefault(find(i), []).append(i)

    for members in groups.values():
        if len(members) < 2:
            continue

        def keeper_rank(i: int) -> tuple:
            row = infos[i]["row"]
            manual = (row.name or "") != (row.source_service_name or "")
            return (0 if manual else 1, row.created_at or datetime.min)

        keeper_i = min(members, key=keeper_rank)
        full_members = [i for i in members if not infos[i]["degraded"]]
        content_pool = full_members or members
        content_i = max(content_pool, key=lambda i: infos[i]["row"].updated_at or datetime.min)

        keeper = infos[keeper_i]["row"]
        source = infos[content_i]["row"]

        # 先删其余行并 flush，避免唯一约束预检查命中待删行
        for i in members:
            if i != keeper_i:
                db.delete(infos[i]["row"])
                result["deleted_rows"] += 1
        db.flush()

        keeper.image = source.image
        keeper.model_id = source.model_id
        keeper.source_model_path = source.source_model_path
        keeper.port = source.port
        keeper.gpu_count = source.gpu_count
        keeper.template_name = source.template_name
        keeper.service_type = source.service_type
        keeper.extra_env = source.extra_env
        keeper.vllm_flags = source.vllm_flags
        keeper.vllm_command = source.vllm_command
        keeper.is_vllm_serve_style = source.is_vllm_serve_style
        keeper.extra_volumes = source.extra_volumes
        keeper.yaml_content = source.yaml_content
        keeper.source_deployment_id = source.source_deployment_id
        keeper.source_server_id = source.source_server_id
        new_source_name = source.source_service_name or ""
        if new_source_name and new_source_name != (keeper.source_service_name or ""):
            clash = (
                db.query(DeploymentSnapshot)
                .filter(
                    DeploymentSnapshot.name == keeper.name,
                    DeploymentSnapshot.source_service_name == new_source_name,
                    DeploymentSnapshot.id != keeper.id,
                )
                .first()
            )
            if not clash:
                keeper.source_service_name = new_source_name
        if not keeper.description:
            for i in sorted(members, key=lambda i: infos[i]["row"].updated_at or datetime.min, reverse=True):
                if infos[i]["row"].description:
                    keeper.description = infos[i]["row"].description
                    break
        keeper.content_fingerprint = infos[content_i]["fp"]
        result["merged_groups"] += 1

    if result["deleted_rows"]:
        db.commit()
        result["final_count"] = db.query(DeploymentSnapshot).count()
        logger.info(
            "方案库去重: 合并 %s 组，删除 %s 行，剩余 %s 条",
            result["merged_groups"], result["deleted_rows"], result["final_count"],
        )
    return result
