"""ModelLocation 与 GPU 估算服务。

提供模型在多台服务器上的路径登记（CRUD）、按名称发现、按 ID 探测，
以及基于权重字节数与 GPU 显存的卡数估算。
"""
import logging
import math
import os
import re
import shlex
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from database.models import Model, ModelLocation, Server
from services.ssh_service import SSHService
from services.deploy_service import REMOTE_MODEL_SEARCH_DIRS, REMOTE_MODEL_FIND_MAXDEPTH

logger = logging.getLogger(__name__)

DEFAULT_VRAM_OVERHEAD_GB = 15
BYTES_PER_GB = 1_000_000_000

# 常见显卡的默认显存（MiB），用于"按机型分别估算"
# 未探测到 gpu_memory_mi 时按此表推导；新增机型直接在此登记
KNOWN_GPU_MEMORY_MI: dict[str, int] = {
    "A100": 81920,
    "A800": 81920,
    "H100": 81920,
    "H800": 81920,
    "H20": 96768,
    "H200": 141312,
    "B200": 192512,
    "L40S": 49152,
    "L20": 49152,
    "4090": 24564,
    "4090D": 24564,
    "3090": 24564,
}


def match_gpu_memory(gpu_name: str | None, gpu_memory_mi: int | None) -> int | None:
    """按显卡名推断单卡显存（MiB）；已有显存值直接返回；未匹配返回 None。"""
    if gpu_memory_mi:
        return int(gpu_memory_mi)
    if not gpu_name:
        return None
    for prefix, mem in KNOWN_GPU_MEMORY_MI.items():
        if prefix.lower() in gpu_name.lower():
            return mem
    return None


def _gpu_display_name(gpu_name: str | None) -> str:
    """把显卡名归一化为短机型名（如 NVIDIA A800-SXM4-80GB → A800），便于前端分组展示。"""
    if not gpu_name:
        return "unknown"
    for prefix in KNOWN_GPU_MEMORY_MI:
        if prefix.lower() in gpu_name.lower():
            return prefix
    return gpu_name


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
    """登记 (model_id, server_id) 的路径；存在则更新，否则新建。

    单一真值入口：所有写 ModelLocation 的代码都必须走这里，
    以保证 path / size_bytes / weight_bytes / Model.path 协同更新。
    """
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
    # 协同步骤内部各自 commit（sync_* 函数是共享入口，保持独立提交语义）。
    # 失败兜底：任一协同步骤异常时回滚，保证 location 落库与协同字段
    # 不会长期处于"删一半/写一半"的不一致状态
    try:
        db.commit()
        db.refresh(loc)
        # 协同：实测尺寸回填 Model.weight_bytes（仅当模型尚未有值，不覆盖用户输入）
        sync_model_weight_from_locations(db, model_id)
        # 协同：Model.path 为空时用本条 location 回填，保持"模型路径"立即可见
        sync_model_path(db, model_id)
    except Exception:
        db.rollback()
        raise
    return loc


def sync_model_weight_from_locations(db: Session, model_id: int) -> None:
    """ModelLocation 尺寸 → Model.weight_bytes 协同（仅当 Model 未填时回填）。"""
    model = db.query(Model).filter(Model.id == model_id).first()
    if not model or model.weight_bytes:
        return
    loc = (
        db.query(ModelLocation)
        .filter(ModelLocation.model_id == model_id, ModelLocation.size_bytes.isnot(None))
        .order_by(ModelLocation.size_bytes.desc())
        .first()
    )
    if loc and loc.size_bytes:
        model.weight_bytes = loc.size_bytes
        db.commit()


def sync_model_path(db: Session, model_id: int) -> None:
    """Model.path 与 ModelLocation 协同：

    - Model.path 为空 且 ModelLocation 至少有一条 → 用第一条 location.path 回填 Model.path
    - Model.path 非空 且无任何 ModelLocation → 创建一条 source='manual' 的 location，
      server_id 取 0 占位（部署流程会按目标服务器重写）
    所有改 Model.path 的入口（create/update/patch/删除 location）都必须调用此函数。

    注意：本函数会 commit 导致 SQLAlchemy expire 对象；调用方如需继续读取
    属性请显式 db.refresh(model)。
    """
    model = db.query(Model).filter(Model.id == model_id).first()
    if not model:
        return
    locs = (
        db.query(ModelLocation)
        .filter(ModelLocation.model_id == model_id)
        .order_by(ModelLocation.id)
        .all()
    )
    changed = False
    if not model.path and locs:
        model.path = locs[0].path
        changed = True
    elif model.path and not locs:
        db.add(
            ModelLocation(
                model_id=model_id,
                server_id=0,  # 中央源路径，未指定服务器
                path=model.path,
                source="manual",
                verified=0,
                last_seen_at=datetime.utcnow(),
            )
        )
        changed = True
    if changed:
        db.commit()


def sync_model_gpu_required(db: Session, model_id: int, gpu_required: Optional[int] = None) -> None:
    """Model.gpu_required 与估算 cards 的协同。

    规则：显式传入 gpu_required 优先（人工更正）；
    未传入时按"参考机型"重算，避免 weight/vram 更新后 cards 仍卡在旧值：
      - vram_override_gb 显式给出 → needed = override
      - 否则 needed = weight_bytes/1e9 + vram_overhead_gb（默认 15）
      - cards = ceil(needed / ref_gpu_mem_gb)，参考机型取所有服务器中最大显存

    容错：模型缺字段（测试 mock / 半迁移状态）时静默跳过，不阻断主流程。
    """
    model = db.query(Model).filter(Model.id == model_id).first()
    if not model:
        return
    if gpu_required is not None:
        try:
            model.gpu_required = int(gpu_required)
            db.commit()
        except Exception:
            db.rollback()
        return
    override = getattr(model, "vram_override_gb", None)
    weight = getattr(model, "weight_bytes", None)
    overhead = getattr(model, "vram_overhead_gb", None) or DEFAULT_VRAM_OVERHEAD_GB
    if override:
        needed_gb = float(override)
    elif weight:
        needed_gb = weight / BYTES_PER_GB + overhead
    else:
        return  # 无权重无法估
    # 用所有服务器中最大的 gpu_memory_mi 作为参考；无服务器数据时按 80GB
    try:
        best_mem_mi = (
            db.query(Server.gpu_memory_mi)
            .filter(Server.gpu_memory_mi.isnot(None))
            .order_by(Server.gpu_memory_mi.desc())
            .first()
        )
    except Exception:
        best_mem_mi = None
    ref_gb = (best_mem_mi[0] / 1024.0) if best_mem_mi else 80.0
    if ref_gb <= 0:
        return
    try:
        model.gpu_required = max(1, math.ceil(needed_gb / ref_gb))
        db.commit()
    except Exception:
        db.rollback()


def cascade_delete_model(db: Session, model_id: int) -> bool:
    """删除 Model 时协同清理 ModelLocation + 把关联 Deployment 标记 failed。

    Deployment.model_id 是 NOT NULL 不能置空；这里采取"软处理"：
    把引用的部署状态置为 failed 并保留记录（用户可在部署列表手动清理）。
    """
    from database.models import Deployment

    model = db.query(Model).filter(Model.id == model_id).first()
    if not model:
        return False
    # 1. 清 ModelLocation
    db.query(ModelLocation).filter(ModelLocation.model_id == model_id).delete()
    # 2. 引用此模型的 Deployment 标 failed（model_id 仍指向已删 id，前端 outerjoin 后显示为空）
    db.query(Deployment).filter(
        Deployment.model_id == model_id,
        Deployment.status.in_(("pending", "running")),
    ).update({"status": "failed"}, synchronize_session=False)
    db.delete(model)
    db.commit()
    return True


def cascade_delete_server(db: Session, server_id: int) -> bool:
    """删除 Server 时协同清理 ModelLocation + 把关联 Deployment 标 failed。"""
    from database.models import Deployment

    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        return False
    db.query(ModelLocation).filter(ModelLocation.server_id == server_id).delete()
    # 老库可能缺 image_locations 表：删除失败记录后继续（该表为衍生数据，
    # 残留可由下次镜像发现覆盖），但绝不能静默吞掉 commit 失败——
    # 前面排队的删除需要回滚重放，否则产生"删一半"的部分提交
    try:
        from database.models import ImageLocation

        db.query(ImageLocation).filter(ImageLocation.server_id == server_id).delete()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("删除服务器 %s 的镜像分布失败（继续删主记录）: %s", server_id, exc)
        # 回滚把 ModelLocation 删除也撤了，重新删一遍保证一致
        db.query(ModelLocation).filter(ModelLocation.server_id == server_id).delete()
    db.query(Deployment).filter(
        Deployment.server_id == server_id,
        Deployment.status.in_(("pending", "running")),
    ).update({"status": "failed"}, synchronize_session=False)
    db.delete(server)
    db.commit()
    return True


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
    # 协同：删掉 location 后若 Model.path 指向它，需要重新同步
    # 注意：旧库的 models.path 列可能仍是 NOT NULL（建表时的约束不能 ALTER），
    # 清空时用 '' 而不是 None，避免触发 IntegrityError
    model = db.query(Model).filter(Model.id == model_id).first()
    if model and model.path == loc.path:
        remaining = (
            db.query(ModelLocation)
            .filter(ModelLocation.model_id == model_id)
            .order_by(ModelLocation.id)
            .first()
        )
        model.path = remaining.path if remaining else ""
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
    exit_code, out, _ = ssh.exec_command(
        f"du -sb {shlex.quote(path)} 2>/dev/null | head -1 | awk '{{print $1}}'"
    )
    if exit_code != 0 or not out.strip():
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def _find_remote_model(ssh: SSHService, model_name: str) -> Optional[str]:
    """在 REMOTE_MODEL_SEARCH_DIRS 下递归查找名为 model_name 的目录，返回第一个命中路径。

    与 deploy_service._search_model_on_server 保持一致（find -maxdepth 共用常量），
    解决 "模型在 /home/<user>/llm_models/<name>" 这种二级目录探测不到的问题。
    """
    for search_dir in REMOTE_MODEL_SEARCH_DIRS:
        cmd = (
            f"find {shlex.quote(search_dir)} -maxdepth {REMOTE_MODEL_FIND_MAXDEPTH} "
            f"-type d -name {shlex.quote(model_name)} 2>/dev/null | head -1"
        )
        exit_code, output, _ = ssh.exec_command(cmd, timeout=60)
        if exit_code == 0 and output.strip():
            return output.strip().splitlines()[0]
    return None


def discover_on_server(db: Session, model_id: int, server_id: int) -> dict:
    """在指定服务器常见目录下搜索模型名，命中则登记为 discovered location。"""
    model = db.get(Model, model_id)
    server = db.get(Server, server_id)
    if not model:
        return {"found": False, "error": "model_not_found"}
    if not server:
        return {"found": False, "error": "server_not_found"}

    ssh = None
    try:
        ssh = _ssh_for(server)
        target = _find_remote_model(ssh, model.name)
        if target:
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
            # 反写 weight_bytes：模型尚未填时优先用磁盘占用（≈权重上限）
            if size_bytes and not model.weight_bytes:
                model.weight_bytes = size_bytes
                db.commit()
                db.refresh(model)
            return {"found": True, "location": loc, "path": target, "size_bytes": size_bytes}
        return {"found": False}
    except Exception as exc:
        logger.warning("discover_on_server 失败: %s", exc)
        return {"found": False, "error": str(exc)}
    finally:
        if ssh:
            ssh.close()


def discover_by_name(db: Session, name: str) -> dict:
    """在所有服务器上按模型名搜索；命中即通过 upsert_location 落库。

    协同：
    - Model 已存在 → upsert_location 写 ModelLocation + 回填 weight_bytes
    - Model 不存在 → 仅返回 hits，由上层 execute_create_model 在创建后落库

    返回结构包含：
    - servers: 命中列表 [{server_id, server_ip, server_name, path, size_bytes}]
    - not_found: 已成功连接但未找到该模型的服务器（透明呈现，证明"已查询未命中"）
    - errors: 连接/认证失败的服务器
    """
    servers = db.query(Server).all()
    model = db.query(Model).filter(Model.name == name).first()
    hits = []
    not_found = []
    errors = []
    for server in servers:
        ssh = None
        try:
            ssh = _ssh_for(server)
            target = _find_remote_model(ssh, name)
            if target:
                size_bytes = _measure_remote_path(ssh, target)
                hits.append(
                    {
                        "server_id": server.id,
                        "server_ip": server.ip,
                        "server_name": server.name,
                        "path": target,
                        "size_bytes": size_bytes,
                    }
                )
                # 模型已存在：真正落库 ModelLocation（修复 docstring 与实现不符）
                if model:
                    upsert_location(
                        db,
                        model_id=model.id,
                        server_id=server.id,
                        path=target,
                        source="discovered",
                        size_bytes=size_bytes,
                        verified=True,
                    )
            else:
                not_found.append(
                    {
                        "server_id": server.id,
                        "server_ip": server.ip,
                        "server_name": server.name,
                        "searched_dirs": list(REMOTE_MODEL_SEARCH_DIRS),
                    }
                )
        except Exception as exc:
            errors.append({"server_id": server.id, "server_ip": server.ip, "error": str(exc)})
        finally:
            if ssh:
                ssh.close()

    # 协同：weight_bytes 已在 upsert_location 内回填；
    # 这里再兜底处理（模型存在但所有服务器都失败的场景不动）
    return {"name": name, "servers": hits, "not_found": not_found, "errors": errors}


# === weight_bytes 自动获取：从模型名推断 ===
# 常见命名: <家族><参数量><变体>，参数量单位 B/M；量化后缀降低有效字节数
_QUANT_BYTES_PER_PARAM = {
    "fp32": 4.0,
    "fp16": 2.0,
    "bf16": 2.0,
    "fp8": 1.0,
    "int8": 1.0,
    "q8": 1.0,
    "int4": 0.5,
    "q4": 0.5,
    "awq": 0.5,
    "gptq": 0.5,
    "gguf-q4": 0.5,
}


def infer_weight_bytes_from_name(name: str) -> int | None:
    """从模型名推断权重字节数。

    支持: Qwen3.6-35B-A3B / Llama-3-70B / deepseek-v3-671B /
          Qwen2.5-32B-Instruct-AWQ / mixtral-8x7B
    未识别返回 None。
    """
    n = name.lower()
    if not n:
        return None
    # 量化后缀（先匹配更具体的）
    quant = 2.0  # 默认按 bf16
    for suffix, bpp in sorted(_QUANT_BYTES_PER_PARAM.items(), key=lambda x: -len(x[0])):
        if suffix in n:
            quant = bpp
            break
    # 主参数量: 数字+B/M
    main = re.search(r"(\d+(?:\.\d+)?)([bm])(?![a-z0-9])", n)
    # MoE: 8x7B → 用激活参数 7B
    moe = re.search(r"(\d+)x(\d+(?:\.\d+)?)([bm])", n)
    if moe:
        try:
            active = float(moe.group(2))
            unit = moe.group(3)
            params = active * (1e9 if unit == "b" else 1e6)
        except ValueError:
            return None
    elif main:
        try:
            val = float(main.group(1))
            unit = main.group(2)
            params = val * (1e9 if unit == "b" else 1e6)
        except ValueError:
            return None
    else:
        return None
    return int(params * quant)


# === weight_bytes 自动获取：本地路径测量 ===
def measure_weight_bytes_from_path(path: str | None) -> int | None:
    """本地 du 测量；路径不存在或失败返回 None。"""
    if not path:
        return None

    if not os.path.exists(path):
        return None
    try:
        total = 0
        if os.path.isfile(path):
            return os.path.getsize(path)
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total or None
    except Exception:
        return None


def auto_fill_weight_bytes(db: Session, model: Model, servers: list[Server] | None = None) -> int | None:
    """自动获取 weight_bytes，全部走"实际查询"，**不做模型名推断**：

    1. 已有值直接返回（不覆盖）
    2. ModelLocation 中已有 size_bytes（取最大值——历史 discovery 实测）
    3. SSH 到服务器常见目录搜索模型并 du 实测（仅当显式传入 servers 时）
    4. Model.path 本地测量（中心源路径）

    Args:
        servers: 参与远程搜索的服务器列表；None 时跳过 SSH（用于只读场景避免阻塞）。
    """
    if model.weight_bytes:
        return model.weight_bytes

    # 1. ModelLocation 已有 size（来自上次 discovery 的 du 实测）
    loc_size = (
        db.query(ModelLocation)
        .filter(ModelLocation.model_id == model.id, ModelLocation.size_bytes.isnot(None))
        .order_by(ModelLocation.size_bytes.desc())
        .first()
    )
    if loc_size and loc_size.size_bytes:
        model.weight_bytes = loc_size.size_bytes
        db.commit()
        db.refresh(model)
        sync_model_gpu_required(db, model.id)  # 协同：weight 更新后重算 cards
        return model.weight_bytes

    # 2. SSH 实测（重，仅在显式提供 servers 时执行）
    if servers:
        remote = _measure_weight_bytes_remote(db, model, servers)
        if remote:
            model.weight_bytes = remote
            db.commit()
            db.refresh(model)
            sync_model_gpu_required(db, model.id)  # 协同
            return model.weight_bytes

    # 3. 本地路径测量（最后一道"实际查询"）
    local = measure_weight_bytes_from_path(model.path)
    if local:
        model.weight_bytes = local
        db.commit()
        db.refresh(model)
        sync_model_gpu_required(db, model.id)  # 协同
        return model.weight_bytes
    # 全部失败：返回 None；不做模型名推断（猜测值不能作为部署依据，
    # 用户可显式调用 estimate_model_cards(refresh=true) 重新实测）
    return None


def _measure_weight_bytes_remote(db: Session, model: Model, servers: list[Server]) -> int | None:
    """SSH 到每台服务器常见目录搜索模型名，du 实测尺寸；取最大值返回。"""
    best: int | None = None
    for server in servers:
        try:
            result = discover_on_server(db, model.id, server.id)
        except Exception as exc:
            logger.warning("远端尺寸测量失败 server=%s: %s", server.ip, exc)
            continue
        if result.get("found") and result.get("size_bytes"):
            size = int(result["size_bytes"])
            if best is None or size > best:
                best = size
    return best


def patch_vram(
    db: Session,
    model_id: int,
    weight_bytes: Optional[int] = None,
    vram_overhead_gb: Optional[int] = None,
    vram_override_gb: Optional[int] = None,
) -> Model:
    model = db.get(Model, model_id)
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
    # 协同：vram 参数变了 → 用最新参数重算 gpu_required（保持单一真值）
    sync_model_gpu_required(db, model_id)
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


def estimate_gpus_per_gpu_type(model: Model, servers: list[Server]) -> list[dict]:
    """按机型（短名）分组所有服务器，对每种机型分别估算卡数。

    Returns:
        [
          {"gpu_name": "A800", "gpu_name_raw": "NVIDIA A800-SXM4-80GB",
           "gpu_memory_gb": 80.0, "server_ids": [1,2,3],
           "cards": 2, "basis": "weight+overhead"},
          ...
        ]
        gpu_memory_mi 缺失时尝试按 gpu_name 推断，仍无法确定则 cards=None。
        weight_bytes 未实测且无 override 时 cards=None（避免误导）。
    """
    if model.vram_override_gb:
        needed_gb = float(model.vram_override_gb)
        basis = "override"
    else:
        if not model.weight_bytes:
            # 权重未实测：返回每台机型的元信息，但 cards=None 提示需要实测
            groups_meta: dict[tuple[str, int], dict] = {}
            for s in servers:
                mem_mi = match_gpu_memory(s.gpu_name, s.gpu_memory_mi)
                short = _gpu_display_name(s.gpu_name)
                key = (short, mem_mi or 0)
                if key not in groups_meta:
                    groups_meta[key] = {
                        "gpu_name": short,
                        "gpu_name_raw": s.gpu_name,
                        "gpu_memory_mi": mem_mi,
                        "gpu_memory_gb": (mem_mi / 1024.0) if mem_mi else None,
                        "server_ids": [],
                    }
                groups_meta[key]["server_ids"].append(s.id)
            out = []
            for entry in groups_meta.values():
                out.append(
                    {
                        "gpu_name": entry["gpu_name"],
                        "gpu_name_raw": entry["gpu_name_raw"],
                        "gpu_memory_mi": entry["gpu_memory_mi"],
                        "gpu_memory_gb": entry["gpu_memory_gb"],
                        "server_ids": entry["server_ids"],
                        "cards": None,
                        "needed_vram_gb": None,
                        "basis": "weight+overhead",
                        "reason": "weight_not_measured",
                    }
                )
            out.sort(key=lambda x: -(x["gpu_memory_gb"] or 0))
            return out
        weight_gb = model.weight_bytes / BYTES_PER_GB
        overhead = model.vram_overhead_gb or DEFAULT_VRAM_OVERHEAD_GB
        needed_gb = weight_gb + overhead
        basis = "weight+overhead"

    groups: dict[tuple[str, int], dict] = {}
    for s in servers:
        mem_mi = match_gpu_memory(s.gpu_name, s.gpu_memory_mi)
        short = _gpu_display_name(s.gpu_name)
        key = (short, mem_mi or 0)
        if key not in groups:
            groups[key] = {
                "gpu_name": short,
                "gpu_name_raw": s.gpu_name,
                "gpu_memory_mi": mem_mi,
                "gpu_memory_gb": (mem_mi / 1024.0) if mem_mi else None,
                "server_ids": [],
            }
        groups[key]["server_ids"].append(s.id)

    result = []
    for entry in groups.values():
        if entry["gpu_memory_gb"]:
            cards = int(math.ceil(needed_gb / entry["gpu_memory_gb"]))
        else:
            cards = None
        result.append(
            {
                "gpu_name": entry["gpu_name"],
                "gpu_name_raw": entry["gpu_name_raw"],
                "gpu_memory_mi": entry["gpu_memory_mi"],
                "gpu_memory_gb": entry["gpu_memory_gb"],
                "server_ids": entry["server_ids"],
                "cards": cards,
                "needed_vram_gb": round(needed_gb, 2),
                "basis": basis,
                "reason": None if entry["gpu_memory_gb"] else "gpu_memory_unknown",
            }
        )
    result.sort(key=lambda x: -(x["gpu_memory_gb"] or 0))
    return result
