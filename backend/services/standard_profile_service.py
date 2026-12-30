"""标准方案档案（StandardProfile）服务。

项目初衷：让不熟悉部署的人能快速部署稳定的模型。
核心约定：
- (模型, 机型, 镜像) 唯一键 → 一套固定部署参数（模板/卡数/vLLM 参数/端口基准）
- 参数三级解析：锁定档案 > 已沉淀档案 > 规则推导（derive）
- 只有验证过（success_count>0 或 is_locked）的档案可供标准部署一键使用；
  纯推导参数必须经专家流程一次成功部署后才「转正」
- 所有部署入口（UI / 智能体 / 克隆 / 快照实例化）的默认值都取自这里
"""
from __future__ import annotations

import json
import logging
import math
import shlex
from datetime import datetime
from typing import Any, Optional

import yaml as _yaml
from sqlalchemy.orm import Session

from database.models import Deployment, DeploymentSnapshot, Model, ModelLocation, Server, StandardProfile
from services.deploy_service import image_ref_key

logger = logging.getLogger(__name__)


def gpu_type_of(server) -> str:
    """服务器 → 机型短名（NVIDIA A800-SXM4-80GB → A800）。"""
    from services.model_location_service import _gpu_display_name

    return _gpu_display_name(getattr(server, "gpu_name", None))


def _loads(text: Optional[str], default):
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


def profile_to_dict(profile: StandardProfile, db: Session | None = None) -> dict[str, Any]:
    verified = bool(profile.success_count and profile.success_count > 0) or bool(profile.is_locked)
    out = {
        "id": profile.id,
        "model_id": profile.model_id,
        "model_name": "",
        "gpu_type": profile.gpu_type,
        "image_ref": profile.image_ref,
        "image_key": profile.image_key,
        "template_name": profile.template_name or "",
        "service_type": profile.service_type or "chat",
        "visibility": getattr(profile, "visibility", None) or "internal",
        "gpu_count": profile.gpu_count or 1,
        "vllm_command": _loads(profile.vllm_command, []),
        "vllm_flags": _loads(profile.vllm_flags, {}),
        "extra_env": _loads(profile.extra_env, {}),
        "extra_volumes": _loads(profile.extra_volumes, []),
        "is_vllm_serve_style": bool(profile.is_vllm_serve_style),
        "base_port": profile.base_port or 34001,
        "is_locked": bool(profile.is_locked),
        "source": profile.source or "sediment",
        "success_count": profile.success_count or 0,
        "last_success_at": profile.last_success_at.isoformat() if profile.last_success_at else None,
        "verified": verified,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
        "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
    }
    if db is not None:
        model = db.query(Model).filter(Model.id == profile.model_id).first()
        out["model_name"] = model.name if model else ""
    return out


# ---------------------------------------------------------------- derive

def derive_profile(db: Session, model: Model, gpu_type: str, image: str) -> dict[str, Any]:
    """纯规则推导（不落库）：卡数按 weight+overhead / 机型显存，模板按镜像名推断。

    返回的 dict 带 source="derived"、verified=False。
    推导结果不能直接供标准部署使用（未验证），仅供专家流程参考。
    """
    from services.model_location_service import (
        DEFAULT_VRAM_OVERHEAD_GB,
        BYTES_PER_GB,
        match_gpu_memory,
    )
    from services.template_service import get_template_service

    ts = get_template_service()
    service_type = "chat"
    template_name = ""
    try:
        tpl = ts.infer_template_name(image, service_type)
        template_name = tpl
        tpl_info = ts.get_template(tpl)
        if tpl_info and tpl_info.metadata.type:
            service_type = tpl_info.metadata.type
    except ValueError:
        template_name = ""
        service_type = "chat"

    # 机型显存：显式 gpu_type 名查 KNOWN_GPU_MEMORY_MI；调用方也可传实际 server 帮助推断
    gpu_mem_mi = match_gpu_memory(gpu_type, None)

    # 卡数换算（与 estimate_gpus 同公式）
    if model.vram_override_gb:
        needed_gb = float(model.vram_override_gb)
        basis = "override"
    else:
        weight_gb = (model.weight_bytes or 0) / BYTES_PER_GB
        overhead = model.vram_overhead_gb or DEFAULT_VRAM_OVERHEAD_GB
        needed_gb = weight_gb + overhead
        basis = "weight+overhead"

    cards: Optional[int] = None
    cards_reason = ""
    if not model.weight_bytes and not model.vram_override_gb:
        cards_reason = "模型权重未实测（weight_bytes 为空），卡数无法推导"
    elif not gpu_mem_mi:
        cards_reason = f"机型 {gpu_type} 显存未知，卡数无法推导"
    else:
        cards = max(1, math.ceil(needed_gb / (gpu_mem_mi / 1024.0)))

    base_port = 34001
    if template_name:
        tpl_info = ts.get_template(template_name)
        if tpl_info:
            base_port = tpl_info.metadata.default_port or 34001

    return {
        "model_id": model.id,
        "gpu_type": gpu_type,
        "image_ref": image,
        "image_key": image_ref_key(image),
        "template_name": template_name,
        "service_type": service_type,
        "gpu_count": cards or model.gpu_required or 1,
        "gpu_count_derived": cards,
        "cards_reason": cards_reason,
        "vllm_command": [],
        "vllm_flags": {},
        "extra_env": {},
        "extra_volumes": [],
        "is_vllm_serve_style": template_name in ("vllm-chat", "vllm-embedding"),
        "base_port": base_port,
        "is_locked": False,
        "source": "derived",
        "success_count": 0,
        "verified": False,
        "basis": basis,
        "needed_vram_gb": round(needed_gb, 2),
    }


# ---------------------------------------------------------------- resolve

def find_profile(db: Session, model_id: int, gpu_type: str, image: str) -> Optional[StandardProfile]:
    """按三维键查档案；image 先精确匹配 image_ref，再归一化 image_key 匹配。"""
    key = image_ref_key(image)
    rows = (
        db.query(StandardProfile)
        .filter(
            StandardProfile.model_id == int(model_id),
            StandardProfile.gpu_type == gpu_type,
        )
        .all()
    )
    for row in rows:
        if row.image_ref == image or (key and row.image_key == key):
            return row
    return None


def resolve_for_deploy(
    db: Session,
    model: Model,
    server: Server,
    image: str = "",
) -> dict[str, Any]:
    """部署取参统一入口：锁定档案 > 已沉淀档案 > 规则推导。

    返回 dict 含完整参数 + provenance：
      resolved_from: "locked" | "sedimented" | "derived" | "none"
      verified: 档案是否已验证（标准部署要求 verified=True）
    image 为空时用该模型在目标机型下的推荐档案（recommend_default 单机型版）。
    """
    gpu_type = gpu_type_of(server)

    if image:
        row = find_profile(db, model.id, gpu_type, image)
        if row:
            data = profile_to_dict(row, db)
            data["resolved_from"] = "locked" if row.is_locked else "sedimented"
            data["profile_id"] = row.id
            return data
        derived = derive_profile(db, model, gpu_type, image)
        derived["resolved_from"] = "derived"
        return derived

    # image 未指定：取该模型在该机型下的最佳档案（锁定 > 成功次数 > 最近成功）
    rows = (
        db.query(StandardProfile)
        .filter(StandardProfile.model_id == model.id, StandardProfile.gpu_type == gpu_type)
        .all()
    )
    if rows:
        best = _pick_best(rows)
        data = profile_to_dict(best, db)
        data["resolved_from"] = "locked" if best.is_locked else "sedimented"
        data["profile_id"] = best.id
        return data

    # 无档案：无镜像可推导时返回 none（调用方决定报错还是引导）
    return {
        "model_id": model.id,
        "gpu_type": gpu_type,
        "image_ref": "",
        "resolved_from": "none",
        "verified": False,
    }


def _pick_best(rows: list[StandardProfile]) -> StandardProfile:
    verified = [r for r in rows if (r.success_count or 0) > 0 or r.is_locked]
    pool = verified or rows
    # 锁定优先，其次成功次数，其次最近成功
    return max(
        pool,
        key=lambda r: (
            1 if r.is_locked else 0,
            r.success_count or 0,
            r.last_success_at or datetime.min,
        ),
    )


def recommend_default(db: Session, model_id: int) -> dict[str, Any]:
    """给定模型返回默认推荐方案（跨机型）：锁定 > 成功次数 > 最近成功。

    无任何档案时返回 {found: False, hint}，引导走方案市场/专家适配。
    """
    model = db.query(Model).filter(Model.id == int(model_id)).first()
    if not model:
        return {"found": False, "hint": "模型不存在"}
    rows = (
        db.query(StandardProfile)
        .filter(StandardProfile.model_id == model.id)
        .all()
    )
    if not rows:
        return {
            "found": False,
            "hint": (
                f"模型 {model.name} 还没有标准方案。"
                "请先通过方案市场适配或高级部署验证一次，成功后自动沉淀为标准方案。"
            ),
        }
    verified = [r for r in rows if (r.success_count or 0) > 0 or r.is_locked]
    if not verified:
        return {
            "found": True,
            "profile": profile_to_dict(_pick_best(rows), db),
            "needs_verification": True,
            "hint": "该模型只有未验证档案，标准部署不可用；请先通过高级部署验证一次。",
        }
    return {"found": True, "profile": profile_to_dict(_pick_best(verified), db), "needs_verification": False}


# ---------------------------------------------------------------- sediment

def sediment_from_success(db: Session, deployment: Deployment, server: Server) -> Optional[StandardProfile]:
    """成功部署后回写档案。锁定档案只加 success_count 不改参数。

    参数提取复用 deployment_snapshot_service.serialize_deployment（同一口径）。
    """
    from services.deployment_snapshot_service import serialize_deployment

    try:
        spec = serialize_deployment(deployment)
    except Exception as exc:
        logger.warning("sediment 参数提取失败 deploy=%s: %s", deployment.id, exc)
        return None

    gpu_type = gpu_type_of(server)
    image = spec["image"] or deployment.image or ""
    if not image or not gpu_type:
        logger.info("sediment 跳过：镜像或机型未知 deploy=%s", deployment.id)
        return None

    # 组装期异常（flush/锁竞争等）必须回滚：session 留脏会让调用方
    # （deploy_service 部署成功后的协同链）后续所有 DB 写被
    # PendingRollbackError 连带丢弃
    try:
        key = image_ref_key(image)
        row = find_profile(db, deployment.model_id, gpu_type, image)
        now = datetime.utcnow()
        if row is None:
            row = StandardProfile(
                model_id=deployment.model_id,
                gpu_type=gpu_type,
                image_ref=image,
                image_key=key,
            )
            db.add(row)
            fill = True
        else:
            fill = not bool(row.is_locked)

        # 降级内容（yaml_content 解析不出 vLLM 参数，如渲染模板兜底）只刷新溯源类
        # 字段：不能拿空参数覆盖已有档案的真实 vllm_command/gpu_count，
        # 否则第二次部署成功会把档案参数清空、后续标准部署按坏参数挑卡。
        from services.deployment_snapshot_service import is_content_degraded
        degraded = is_content_degraded(spec)

        if fill and not degraded:
            row.template_name = spec.get("template_name") or row.template_name
            row.service_type = spec.get("service_type") or "chat"
            row.visibility = spec.get("visibility") or row.visibility or "internal"
            row.gpu_count = spec.get("gpu_count") or row.gpu_count or 1
            row.vllm_command = json.dumps(spec.get("vllm_command") or [], ensure_ascii=False)
            row.vllm_flags = json.dumps(spec.get("vllm_flags") or {}, ensure_ascii=False)
            row.extra_env = json.dumps(spec.get("extra_env") or [], ensure_ascii=False)
            row.extra_volumes = json.dumps(spec.get("extra_volumes") or [], ensure_ascii=False)
            row.is_vllm_serve_style = 1 if spec.get("is_vllm_serve_style") else 0
            # 端口是实例属性（探测 +1 出来的 34005 也是它），指纹层已明确排除；
            # 只在新档案初始化时落一个基准值，已有档案不被实例端口污染
            if row.base_port is None:
                row.base_port = spec.get("port") or 34001
            if row.source != "manual":
                row.source = "sediment"
        elif fill and degraded:
            # 降级内容不覆盖已有参数。新建档案时写 template/service_type，
            # gpu_count 直接数部署行的 GPU（parse_clone_spec 解析渲染模板时
            # tp_size 兜底 1，不能信）；已有档案的 gpu_count 保持原值。
            row.template_name = spec.get("template_name") or row.template_name
            row.service_type = spec.get("service_type") or "chat"
            if row.gpu_count is None:
                row.gpu_count = len(
                    [g for g in (deployment.gpus or "").split(",") if g.strip()]
                ) or 1
            if row.base_port is None:
                row.base_port = spec.get("port") or 34001
            if row.source != "manual":
                row.source = "sediment"
        row.success_count = (row.success_count or 0) + 1
        row.last_success_at = now
    except Exception as exc:
        db.rollback()
        logger.warning("标准方案沉淀组装失败 deploy=%s: %s", deployment.id, exc)
        return None
    try:
        db.commit()
        db.refresh(row)
        logger.info(
            "标准方案沉淀: model=%s gpu=%s image=%s locked=%s count=%s",
            row.model_id, row.gpu_type, row.image_key, row.is_locked, row.success_count,
        )
    except Exception as exc:
        db.rollback()
        logger.warning("标准方案沉淀落库失败: %s", exc)
        return None
    return row


def list_profiles(db: Session, model_id: Optional[int] = None, gpu_type: Optional[str] = None) -> list[dict]:
    query = db.query(StandardProfile)
    if model_id:
        query = query.filter(StandardProfile.model_id == int(model_id))
    if gpu_type:
        query = query.filter(StandardProfile.gpu_type == gpu_type)
    rows = query.order_by(StandardProfile.model_id, StandardProfile.gpu_type).all()
    return [profile_to_dict(r, db) for r in rows]


def get_profile(db: Session, profile_id: int) -> Optional[dict]:
    row = db.query(StandardProfile).filter(StandardProfile.id == int(profile_id)).first()
    return profile_to_dict(row, db) if row else None


def set_locked(db: Session, profile_id: int, locked: bool) -> Optional[dict]:
    row = db.query(StandardProfile).filter(StandardProfile.id == int(profile_id)).first()
    if not row:
        return None
    row.is_locked = 1 if locked else 0
    db.commit()
    return profile_to_dict(row, db)


_EDITABLE_FIELDS = {
    "image_ref": str,
    "template_name": str,
    "service_type": str,
    "gpu_count": int,
    "base_port": int,
    "is_vllm_serve_style": bool,
    "vllm_command": list,
    "vllm_flags": dict,
    "extra_env": dict,
    "extra_volumes": list,
}


def update_profile(db: Session, profile_id: int, updates: dict[str, Any]) -> Optional[dict]:
    """人工编辑档案参数；source 转为 manual（此后 sediment 仍可覆盖，除非锁定）。"""
    row = db.query(StandardProfile).filter(StandardProfile.id == int(profile_id)).first()
    if not row:
        return None
    for field, typ in _EDITABLE_FIELDS.items():
        if field not in updates or updates[field] is None:
            continue
        value = updates[field]
        if field == "image_ref":
            row.image_ref = str(value)
            row.image_key = image_ref_key(str(value))
        elif field in ("vllm_command", "extra_volumes"):
            setattr(row, field, json.dumps([str(v) for v in value], ensure_ascii=False))
        elif field in ("vllm_flags", "extra_env"):
            setattr(row, field, json.dumps({str(k): v for k, v in value.items()}, ensure_ascii=False))
        elif field == "is_vllm_serve_style":
            setattr(row, field, 1 if value else 0)
        else:
            setattr(row, field, typ(value))
    row.source = "manual"
    db.commit()
    return profile_to_dict(row, db)


def delete_profile(db: Session, profile_id: int) -> bool:
    row = db.query(StandardProfile).filter(StandardProfile.id == int(profile_id)).first()
    if not row:
        return False
    db.delete(row)
    db.commit()
    return True


# ---------------------------------------------------------------- command preview

def build_deploy_command_preview(
    db: Session,
    profile: StandardProfile,
    server: Server,
    *,
    gpus: str = "",
    port: int | None = None,
    service_name: str = "",
    check_mounts: bool = True,
) -> dict[str, Any]:
    """渲染标准方案的完整 docker run 命令（与真实部署同一模板管线），并检查挂载文件存在性。

    与 _run_deployment_impl 完全同构：模板解析 → params 组装 → apply_extra_env_to_params
    （vllm_command 路径重写/端口对齐）→ render → build_docker_run_command。
    挂载检查：模型目录（需含权重）、key 目录（需非空）、extra_volumes 各自的源路径
    在目标机是否存在（SSH test -e）；--chat-template 等路径标志核对挂载覆盖。

    Returns:
      {
        "docker_run": str,            # 完整 docker run 命令（gpu_mode 按目标机探测）
        "yaml_content": str,          # 渲染出的部署 YAML
        "mounts": [                   # 挂载清单与存在性
          {"source": str, "target": str, "kind": "key_dir|model|extra", "exists": bool}
        ],
        "gpu_mode": "gpus" | "runtime",
        "warnings": [str],            # 缺文件等警告
        "service_name": str, "port": int, "gpus": str,
      }
    """
    from services.deploy_service import (
        REMOTE_KEY_DIR,
        REMOTE_MODEL_DIR,
        _remote_dir_has_weights,
        apply_extra_env_to_params,
        build_docker_run_command,
        detect_gpu_launch_mode,
    )
    from services.ssh_service import SSHService
    from services.template_service import get_template_service

    model = db.query(Model).filter(Model.id == profile.model_id).first()
    if not model:
        raise ValueError(f"档案引用的模型 {profile.model_id} 不存在")

    data = profile_to_dict(profile, db)
    gpu_list = [g.strip() for g in gpus.split(",") if g.strip()] or [
        str(i) for i in range(int(data["gpu_count"] or 1))
    ]
    final_port = port or data["base_port"]
    name = service_name or f"{model.name}-{data['gpu_type']}".lower()

    warnings: list[str] = []
    mounts: list[dict[str, Any]] = []
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key or None,
            port=getattr(server, "ssh_port", None) or 22,
        )
    except Exception as exc:
        warnings.append(
            f"无法连接 {server.name}（{server.ip}）：跳过挂载文件检查，"
            f"GPU 注入方式按默认 runtime 渲染。部署时会真实校验。原因: {exc.__class__.__name__}"
        )
    ssh_alive = ssh is not None
    if ssh_alive:
        try:
            ssh.exec_command("true", timeout=8)
        except Exception as exc:
            ssh_alive = False
            warnings.append(
                f"无法连接 {server.name}（{server.ip}）：跳过挂载文件检查，"
                f"GPU 注入方式按默认 runtime 渲染。部署时会真实校验。原因: {exc.__class__.__name__}"
            )
            try:
                ssh.close()
            except Exception:
                pass
            ssh = None

    try:
        # ---- 模型路径：与真实部署同口径（登记路径有权重 > 默认同步目录）----
        loc = (
            db.query(ModelLocation)
            .filter(ModelLocation.model_id == model.id, ModelLocation.server_id == server.id)
            .first()
        )
        model_missing = True
        if ssh_alive and loc and _remote_dir_has_weights(ssh, loc.path):
            model_path = loc.path
            model_missing = False
        elif loc:
            model_path = loc.path
        else:
            model_path = f"{REMOTE_MODEL_DIR}/{model.name}"  # 部署时 rsync 同步到此
        key_dir = f"{REMOTE_KEY_DIR}/{model.name}" if model.key_path else ""

        # ---- 渲染 YAML：与 _run_deployment_impl 同构 ----
        ts = get_template_service()
        template_name = data["template_name"] or ts.infer_template_name(data["image_ref"], data["service_type"])
        tpl = ts.resolve_deploy_template(template_name, data["image_ref"], data["service_type"])
        serve_style_default = template_name in ("vllm-chat", "vllm-embedding")
        params = {
            "image": data["image_ref"],
            "gpus": ",".join(gpu_list),
            "model_path": model_path,
            "model_name": model.name,
            "port": final_port,
            "tp_size": len(gpu_list),
            "MODEL": f"/workspace/{model.name}",
            "TENSOR_PARALLEL_SIZE": len(gpu_list),
            "consul_host": "",
            "consul_token": "",
            "consul_port": 8500,
            "service_name": name,
            "key_path": key_dir,
            "gpu_list": gpu_list,
            "allow_consul": "false",
            "api_key": "",
            "protocol": "http",
            "vllm_command": [],
            "is_vllm_serve_style": serve_style_default,
            "extra_volumes": [],
            "extra_env_list": [],
        }
        extra_env = dict(data.get("extra_env") or {})
        if data["vllm_command"]:
            extra_env["vllm_command"] = data["vllm_command"]
            extra_env["is_vllm_serve_style"] = bool(data["is_vllm_serve_style"])
            extra_env["source_model_path"] = ""
            extra_env["extra_volumes"] = data["extra_volumes"] or []
        if extra_env:
            apply_extra_env_to_params(
                params, extra_env,
                model_name=model.name,
                src_model_host_path=model_path,
                port=final_port,
            )
            params.update(extra_env)
        errors = ts.validate_params(tpl.name, params)
        if errors:
            raise ValueError(f"模板参数校验失败: {'; '.join(errors)}")
        yaml_content = ts.render_template(tpl.name, params)

        # gpu_mode 按目标机 Docker 实测（与真实部署一致）；SSH 不可达时用默认
        gpu_mode = detect_gpu_launch_mode(ssh) if ssh_alive else "runtime"
        docker_run = build_docker_run_command(yaml_content, gpu_mode=gpu_mode)

        # ---- 挂载清单与存在性检查 ----
        spec = _yaml.safe_load(yaml_content) or {}
        volumes = [str(v).strip() for v in (spec.get("volumes") or []) if str(v).strip()]

        if check_mounts and ssh_alive:
            for vol in volumes:
                source, _, rest = vol.partition(":")
                target = rest.split(":")[0] if rest else ""
                src = source.strip()
                if not src.startswith("/"):
                    continue  # named volume 等非宿主路径
                if src == "/etc/localtime" or target == "/etc/localtime":
                    continue  # 系统时区挂载，一定存在
                kind = "extra"
                if src == model_path:
                    kind = "model"
                elif key_dir and src == key_dir:
                    kind = "key_dir"
                quoted = shlex.quote(src)
                if kind == "model":
                    exists = not model_missing
                    if not exists and _remote_dir_has_weights(ssh, src):
                        exists = True
                else:
                    code, out, _ = ssh.exec_command(f"test -e {quoted} && echo OK || echo MISSING", timeout=20)
                    exists = (out or "").strip() == "OK"
                missing_files: list[str] = []
                if exists and kind == "key_dir":
                    # key 目录不能是空的：部署需要的 key_list 等文件必须实际存在
                    _, listing, _ = ssh.exec_command(f"ls -1 {quoted} 2>/dev/null | head -5", timeout=20)
                    if not (listing or "").strip():
                        exists = False
                        missing_files.append("(空目录)")
                        warnings.append(f"key 目录 {src} 是空的：部署需要的 key_list 等文件不存在，请先放置或同步")
                mounts.append({"source": src, "target": target, "kind": kind, "exists": exists})
                if not exists and kind == "key_dir":
                    warnings.append(
                        f"key 目录 {src} 在目标机不存在。模型配置了 key 文件（{model.key_path}），"
                        "部署时会自动同步，但可先在预览确认源文件仍在控制机。"
                    )
                elif not exists and kind == "extra":
                    warnings.append(
                        f"挂载源不存在：{src} → {target}（额外挂载）。"
                        "部署会失败或行为异常，请先在目标机放置该文件/目录。"
                    )
                elif not exists and kind == "model":
                    warnings.append(
                        f"模型目录 {src} 在 {server.name} 上不存在；部署时会自动从控制机 rsync 同步"
                        + (f"（控制机源：{model.path}）" if model.path else "（控制机也无源路径，请先在模型分布登记）")
                    )

            # vllm_command 里引用的容器内文件（--model/--chat-template 等路径标志）核对挂载覆盖
            path_flags = {"--model", "--chat-template", "--tokenizer", "--config", "--key-list"}
            for i, tok in enumerate(params["vllm_command"] or []):
                if tok in path_flags and i + 1 < len(params["vllm_command"]):
                    container_path = str(params["vllm_command"][i + 1])
                    if container_path.startswith("/"):
                        covered = any(
                            m["target"] and (
                                container_path == m["target"]
                                or container_path.startswith(m["target"].rstrip("/") + "/")
                            )
                            for m in mounts
                        )
                        if not covered:
                            warnings.append(
                                f"启动参数 {tok} 引用容器内路径 {container_path}，但没有对应挂载覆盖它；"
                                "启动会因文件不存在失败。"
                            )
    finally:
        if ssh is not None:
            try:
                ssh.close()
            except Exception:
                pass

    return {
        "docker_run": docker_run,
        "yaml_content": yaml_content,
        "mounts": mounts,
        "gpu_mode": gpu_mode,
        "warnings": warnings,
        "service_name": name,
        "port": final_port,
        "gpus": ",".join(gpu_list),
    }



def backfill_from_snapshots(db: Session) -> dict[str, int]:
    """存量 DeploymentSnapshot → StandardProfile 回填（init_db 启动时调用，幂等）。

    按 (model, gpu_type, image) 分组；gpu_type 从快照的 source_server_id 反查，
    服务器已删或 model_id 为空的快照丢弃。每组取最新快照参数，success_count 取组数。
    """
    created = skipped = dropped = 0
    rows = db.query(DeploymentSnapshot).all()
    groups: dict[tuple[int, str, str], list[DeploymentSnapshot]] = {}
    for snap in rows:
        if not snap.model_id or not snap.image:
            dropped += 1
            continue
        server = (
            db.query(Server).filter(Server.id == snap.source_server_id).first()
            if snap.source_server_id
            else None
        )
        if not server or not getattr(server, "gpu_name", None):
            dropped += 1
            continue
        gpu_type = gpu_type_of(server)
        key = (snap.model_id, gpu_type, image_ref_key(snap.image))
        groups.setdefault(key, []).append(snap)

    for (model_id, gpu_type, key), snaps in groups.items():
        existing = (
            db.query(StandardProfile)
            .filter(
                StandardProfile.model_id == model_id,
                StandardProfile.gpu_type == gpu_type,
                StandardProfile.image_key == key,
            )
            .first()
        )
        if existing:
            skipped += 1
            continue
        newest = max(snaps, key=lambda s: s.updated_at or s.created_at or datetime.min)

        def _j(text, default):
            return _loads(text, default)

        row = StandardProfile(
            model_id=model_id,
            gpu_type=gpu_type,
            image_ref=newest.image,
            image_key=key,
            template_name=newest.template_name,
            service_type=newest.service_type or "chat",
            gpu_count=newest.gpu_count or 1,
            vllm_command=newest.vllm_command,
            vllm_flags=newest.vllm_flags,
            extra_env=newest.extra_env,
            extra_volumes=newest.extra_volumes,
            is_vllm_serve_style=newest.is_vllm_serve_style or 0,
            base_port=newest.port or 34001,
            is_locked=0,
            source="sediment",
            success_count=len(snaps),
            last_success_at=newest.updated_at or newest.created_at,
        )
        db.add(row)
        created += 1
    if created:
        db.commit()
    return {"created": created, "skipped": skipped, "dropped": dropped}
