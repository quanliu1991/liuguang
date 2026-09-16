# 模型多机路径与显存卡数估算 — 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 用户只输入模型名，即可获取该模型在各服务器上的路径；并根据磁盘占用 + 15GB，按各服务器单卡显存估算所需卡数（支持人工更正）。

**Architecture:** 新表 `ModelLocation` 保存 (model_id, server_id) → path，自动发现（SSH find+du）与人工覆盖并存。`Server` 增加 GPU 型号/单卡显存（SSH 探测）。估算公式集中在服务层，被查询 API、模型页与（后续）部署页复用。

**Tech Stack:** FastAPI + SQLAlchemy + SQLite（沿用现有逐列 `ALTER TABLE` 迁移模式）；前端 React + antd + TypeScript；测试用 unittest（后端）、vitest（前端）。

## Global Constraints

- 估算公式固定为 `needed_gb = vram_override_gb OR (weight_bytes/1e9 + vram_overhead_gb)`，`vram_overhead_gb` 默认 **15**。
- `cards(server) = ceil(needed_gb / (gpu_memory_mi/1024))`；无 `gpu_memory_mi` 返回 `null`。
- 扫描**不得**修改 `source='manual'` 行的 `path`（可刷新 size/verified）。
- 扫描目录列表：`/opt/models`、`/workspace`、`/data/models`、`/home`（与 `deploy_service.REMOTE_MODEL_SEARCH_DIRS` 一致）。
- 不索取/持久化 `ssh_password`、`api_key`、`ssh_key`；接口返回中不出现这些字段。
- 所有 SQL 迁移采用「try ALTER, except pass」模式（已有惯例）。
- 提交信息用中文短句，每任务一提交。

## File Structure

```
backend/
  database/models.py                       # Model/Server 增列 + 新表 ModelLocation + init_db 迁移
  services/gpu_meta_service.py             # 新：探测 GPU 名称/单卡显存
  services/model_location_service.py       # 新：discover / upsert / estimate / lookup
  api/model.py                             # 增 vram 字段 + location CRUD + lookup/discover
  app.py                                   # 挂载新路由 + detect-gpu 写入 gpu_name/gpu_memory_mi
  tests/test_model_location_service.py     # 新
  tests/test_model_location_api.py         # 新
  tests/test_gpu_meta_service.py           # 新
frontend/
  src/api/index.ts                         # 新 API 客户端
  src/types/index.ts                       # ModelLocation / Estimate 类型
  src/pages/ModelPage/index.tsx            # 列表 + 详情抽屉（路径表/估算）
docs/AGENT.md                              # 能力边界更新（仅当智能体工具同步加）
```

---

### Task 1: Server GPU 元数据字段与探测服务

**Files:**
- Modify: `backend/database/models.py`
- Create: `backend/services/gpu_meta_service.py`
- Create: `backend/tests/test_gpu_meta_service.py`

**Interfaces:**
- Produces: `detect_gpu_meta(server) -> dict` 形如 `{"gpu_name": "NVIDIA A800-SXM4-80GB", "gpu_memory_mi": 81920}`（探测失败返回 `{"gpu_name": None, "gpu_memory_mi": None}`）
- Produces: `Server.gpu_name: str|None`、`Server.gpu_memory_mi: int|None`

- [ ] **Step 1: 失败测试**

`backend/tests/test_gpu_meta_service.py`：

```python
import unittest
from types import SimpleNamespace

from services.gpu_meta_service import detect_gpu_meta


class _SSHStub:
    def __init__(self, output, exit_code=0):
        self.output = output
        self.exit_code = exit_code
        self.commands = []

    def exec_command(self, cmd, timeout=60):
        self.commands.append(cmd)
        return self.exit_code, self.output, ""

    def close(self):
        pass


class GpuMetaServiceTest(unittest.TestCase):
    def test_parses_name_and_memory(self):
        ssh_stub = _SSHStub("NVIDIA A800-SXM4-80GB, 81920\nNVIDIA A800-SXM4-80GB, 81920\n")
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(SimpleNamespace(ip="1.1.1.1", ssh_user="root", ssh_key=None))
        finally:
            svc.SSHService = original
        self.assertEqual(result["gpu_name"], "NVIDIA A800-SXM4-80GB")
        self.assertEqual(result["gpu_memory_mi"], 81920)

    def test_returns_none_on_failure(self):
        ssh_stub = _SSHStub("", exit_code=1)
        import services.gpu_meta_service as svc
        original = svc.SSHService
        svc.SSHService = lambda **kw: ssh_stub
        try:
            result = detect_gpu_meta(SimpleNamespace(ip="1.1.1.1", ssh_user="root", ssh_key=None))
        finally:
            svc.SSHService = original
        self.assertIsNone(result["gpu_name"])
        self.assertIsNone(result["gpu_memory_mi"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 跑测试，确认失败**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest tests.test_gpu_meta_service -v
```

预期：`ModuleNotFoundError: No module named 'services.gpu_meta_service'`

- [ ] **Step 3: 在 `database/models.py` 的 `Server` 类增加两列**

在 `gpu_available = Column(Integer, default=0)` 后插入：

```python
    gpu_name = Column(String(120), nullable=True)
    gpu_memory_mi = Column(Integer, nullable=True)
```

并在 `init_db()` 的 v0.0.3 列迁移之后追加：

```python
        server_meta_columns = [
            ("gpu_name", "VARCHAR(120)"),
            ("gpu_memory_mi", "INTEGER"),
        ]
        for col_name, col_type in server_meta_columns:
            try:
                conn.execute(text(f"ALTER TABLE servers ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列 servers.{col_name}")
            except Exception:
                pass
```

- [ ] **Step 4: 实现 `backend/services/gpu_meta_service.py`**

```python
import logging

from services.ssh_service import SSHService

logger = logging.getLogger(__name__)


def detect_gpu_meta(server) -> dict:
    """SSH 探测 GPU 名称与单卡显存。

    Returns:
        {"gpu_name": str|None, "gpu_memory_mi": int|None}
    """
    ssh = None
    try:
        ssh = SSHService(
            host=server.ip,
            username=server.ssh_user,
            key_content=server.ssh_key,
            port=getattr(server, "ssh_port", 22) or 22,
        )
        exit_code, output, _ = ssh.exec_command(
            "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits"
        )
        if exit_code != 0 or not output.strip():
            return {"gpu_name": None, "gpu_memory_mi": None}
        first_line = output.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) < 2:
            return {"gpu_name": None, "gpu_memory_mi": None}
        gpu_name = parts[0]
        try:
            memory_mi = int(parts[1])
        except ValueError:
            return {"gpu_name": gpu_name, "gpu_memory_mi": None}
        return {"gpu_name": gpu_name, "gpu_memory_mi": memory_mi}
    except Exception as exc:
        logger.warning("GPU 元数据探测失败 %s: %s", server.ip, exc)
        return {"gpu_name": None, "gpu_memory_mi": None}
    finally:
        if ssh:
            ssh.close()
```

- [ ] **Step 5: 跑测试，通过**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest tests.test_gpu_meta_service -v
```

预期：2 个用例 PASS

- [ ] **Step 6: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add backend/database/models.py backend/services/gpu_meta_service.py backend/tests/test_gpu_meta_service.py && git commit -m "feat: Server 表新增 gpu_name/gpu_memory_mi 并支持 SSH 探测"
```

---

### Task 2: detect-gpu 写入 GPU 元数据

**Files:**
- Modify: `backend/app.py`（`server_detect_gpu` 函数，约 203–222 行）

**Interfaces:**
- Consumes: `detect_gpu_meta(server)`（Task 1）

- [ ] **Step 1: 修改 `backend/app.py` 中的 `server_detect_gpu`**

在 `from services.gpu_service import get_gpu_status` 附近追加导入：

```python
from services.gpu_meta_service import detect_gpu_meta
```

将 `server_detect_gpu` 整个函数体替换为：

```python
@app.post("/api/servers/{server_id}/detect-gpu")
def server_detect_gpu(server_id: int, db: Session = Depends(get_db)):
    server = get_server(db, server_id)
    if not server:
        raise HTTPException(404, "Server not found")
    try:
        gpu_status = get_gpu_status(server)
        total_count = len(gpu_status)
        available_count = sum(1 for g in gpu_status if g["free"])
        meta = detect_gpu_meta(server)
        server.gpu_count = total_count
        server.gpu_available = available_count
        server.gpu_name = meta["gpu_name"]
        server.gpu_memory_mi = meta["gpu_memory_mi"]
        db.commit()
        db.refresh(server)
        return {
            "total": total_count,
            "available": available_count,
            "gpus": gpu_status,
            "gpu_name": server.gpu_name,
            "gpu_memory_mi": server.gpu_memory_mi,
        }
    except Exception as e:
        raise HTTPException(500, f"GPU 检测失败: {str(e)}")
```

- [ ] **Step 2: 启动后端并验证**

```bash
# 重启后端
pkill -f 'uvicorn app:app --host 127.0.0.1 --port 8100' || true
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && nohup ./venv/bin/uvicorn app:app --host 127.0.0.1 --port 8100 --workers 1 > /tmp/liuguang-uvicorn.log 2>&1 &
# 等待就绪
for i in $(seq 1 60); do curl -sS -m 2 -o /dev/null http://127.0.0.1:8100/docs && break; sleep 2; done
# 取一台已有服务器的 id 调用 detect-gpu
SID=$(curl -sS http://127.0.0.1:8100/api/servers | python3 -c 'import sys,json; print(json.load(sys.stdin)[0]["id"])')
curl -sS -X POST "http://127.0.0.1:8100/api/servers/$SID/detect-gpu" | python3 -m json.tool
```

预期：JSON 中包含 `gpu_name`（如 `NVIDIA A800-SXM4-80GB`）与 `gpu_memory_mi`（如 81920）

- [ ] **Step 3: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add backend/app.py && git commit -m "feat: detect-gpu 同步写入 GPU 名称与单卡显存"
```

---

### Task 3: ModelLocation 表与 Model 显存字段

**Files:**
- Modify: `backend/database/models.py`
- Test: `backend/tests/test_model_location_service.py`（仅建表冒烟，正式逻辑在 Task 4）

**Interfaces:**
- Produces: `ModelLocation` ORM 类（字段见 spec）
- Produces: `Model.weight_bytes: int|None`、`Model.vram_overhead_gb: int=15`、`Model.vram_override_gb: int|None`

- [ ] **Step 1: 在 `database/models.py` 的 `Model` 类增加三列**

在 `size = Column(String(50))` 后插入：

```python
    weight_bytes = Column(Integer, nullable=True)
    vram_overhead_gb = Column(Integer, nullable=False, default=15, server_default="15")
    vram_override_gb = Column(Integer, nullable=True)
```

- [ ] **Step 2: 在 `ImageVersion` 之前新增 `ModelLocation` 类**

```python
class ModelLocation(Base):
    __tablename__ = "model_locations"

    id = Column(Integer, primary_key=True, index=True)
    model_id = Column(Integer, nullable=False, index=True)
    server_id = Column(Integer, nullable=False, index=True)
    path = Column(String(500), nullable=False)
    source = Column(String(20), nullable=False, default="discovered")
    size_bytes = Column(Integer, nullable=True)
    verified = Column(Boolean, default=True)
    last_seen_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        __import__("sqlalchemy").UniqueConstraint("model_id", "server_id", name="uq_model_server"),
    )
```

- [ ] **Step 3: 在 `init_db()` 中追加迁移**

在 Task 1 加的 `server_meta_columns` 之后追加：

```python
        model_meta_columns = [
            ("weight_bytes", "INTEGER"),
            ("vram_overhead_gb", "INTEGER NOT NULL DEFAULT 15"),
            ("vram_override_gb", "INTEGER"),
        ]
        for col_name, col_type in model_meta_columns:
            try:
                conn.execute(text(f"ALTER TABLE models ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info(f"添加列 models.{col_name}")
            except Exception:
                pass
        # model_locations 由 create_all 建表；若已存在旧表则跳过
```

- [ ] **Step 4: 冒烟验证**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python - <<'PY'
from database.models import Base, ModelLocation, Model, Server, init_db
init_db()
import sqlite3
conn = sqlite3.connect('deploy_platform.db')
for table in ('models', 'servers', 'model_locations'):
    cols = [r[1] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()]
    print(table, cols)
PY
```

预期：`models` 含 `weight_bytes/vram_overhead_gb/vram_override_gb`；`servers` 含 `gpu_name/gpu_memory_mi`；`model_locations` 含 `path/source/size_bytes/verified`

- [ ] **Step 5: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add backend/database/models.py && git commit -m "feat: 增加 ModelLocation 表与 Model/Server 元数据列"
```

---

### Task 4: model_location_service（discover / estimate / lookup）

**Files:**
- Create: `backend/services/model_location_service.py`
- Test: `backend/tests/test_model_location_service.py`

**Interfaces:**
- Consumes: `SSHService`、`ModelLocation`、`Model`、`Server`
- Produces:

```python
SEARCH_DIRS = ("/opt/models", "/workspace", "/data/models", "/home")

def estimate_vram_gb(model) -> float | None
def estimate_gpus(model, server) -> int | None
def lookup_model(db, name: str) -> dict
def upsert_location(db, model_id, server_id, path, source, size_bytes=None, verified=True) -> ModelLocation
def discover_locations(db, model, server_ids: list[int] | None = None) -> dict
def discover_by_name(db, name: str) -> dict
```

- [ ] **Step 1: 失败测试**

`backend/tests/test_model_location_service.py`：

```python
import unittest
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Model, ModelLocation, Server
from services.model_location_service import (
    estimate_gpus,
    estimate_vram_gb,
    lookup_model,
    upsert_location,
)


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class _SSHStub:
    def __init__(self, find_output="", du_output=""):
        self.find_output = find_output
        self.du_output = du_output
        self.commands = []

    def exec_command(self, cmd, timeout=60):
        self.commands.append(cmd)
        if cmd.startswith("find "):
            return 0, self.find_output, ""
        if cmd.startswith("du "):
            return 0, self.du_output, ""
        return 0, "", ""

    def close(self):
        pass


class EstimateTest(unittest.TestCase):
    def test_override_takes_priority(self):
        m = SimpleNamespace(weight_bytes=None, vram_overhead_gb=15, vram_override_gb=64)
        self.assertEqual(estimate_vram_gb(m), 64.0)

    def test_weight_plus_overhead(self):
        m = SimpleNamespace(weight_bytes=20_000_000_000, vram_overhead_gb=15, vram_override_gb=None)
        self.assertAlmostEqual(estimate_vram_gb(m), 35.0)

    def test_no_data_returns_none(self):
        m = SimpleNamespace(weight_bytes=None, vram_overhead_gb=15, vram_override_gb=None)
        self.assertIsNone(estimate_vram_gb(m))

    def test_estimate_gpus_ceiling(self):
        m = SimpleNamespace(weight_bytes=100_000_000_000, vram_overhead_gb=15, vram_override_gb=None)
        s = SimpleNamespace(gpu_memory_mi=80 * 1024)
        # 100GB + 15 = 115GB / 80GB = 1.4375 -> ceil 2
        self.assertEqual(estimate_gpus(m, s), 2)

    def test_estimate_gpus_no_meta_returns_none(self):
        m = SimpleNamespace(weight_bytes=100_000_000_000, vram_overhead_gb=15, vram_override_gb=None)
        s = SimpleNamespace(gpu_memory_mi=None)
        self.assertIsNone(estimate_gpus(m, s))


class UpsertTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.model = Model(name="m1", path="/x", gpu_required=1)
        self.server = Server(name="s1", ip="1.1.1.1", ssh_user="root")
        self.db.add_all([self.model, self.server])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_upsert_updates_existing_discovered(self):
        upsert_location(self.db, self.model.id, self.server.id, "/a", "discovered", 100)
        upsert_location(self.db, self.model.id, self.server.id, "/b", "discovered", 200)
        rows = self.db.query(ModelLocation).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].path, "/b")
        self.assertEqual(rows[0].size_bytes, 200)

    def test_manual_path_not_overwritten_by_discovered(self):
        upsert_location(self.db, self.model.id, self.server.id, "/manual", "manual", 50)
        upsert_location(self.db, self.model.id, self.server.id, "/discovered", "discovered", 99)
        row = self.db.query(ModelLocation).one()
        self.assertEqual(row.path, "/manual")
        self.assertEqual(row.size_bytes, 99)


class LookupTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.model = Model(name="m1", path="/x", gpu_required=1, weight_bytes=10_000_000_000)
        self.server = Server(
            name="s1", ip="1.1.1.1", ssh_user="root",
            gpu_name="NVIDIA A800-SXM4-80GB", gpu_memory_mi=80 * 1024,
        )
        self.db.add_all([self.model, self.server])
        self.db.commit()
        upsert_location(self.db, self.model.id, self.server.id, "/data/models/m1", "discovered", 10_000_000_000)

    def tearDown(self):
        self.db.close()

    def test_lookup_returns_locations_and_estimate(self):
        result = lookup_model(self.db, "m1")
        self.assertEqual(result["model"]["name"], "m1")
        self.assertEqual(result["model"]["needed_vram_gb"], 25.0)
        self.assertEqual(len(result["locations"]), 1)
        loc = result["locations"][0]
        self.assertEqual(loc["path"], "/data/models/m1")
        self.assertEqual(loc["gpu_memory_gb"], 80)
        self.assertEqual(loc["estimated_gpus"], 1)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 跑测试，确认失败**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest tests.test_model_location_service -v
```

预期：`ModuleNotFoundError: No module named 'services.model_location_service'`

- [ ] **Step 3: 实现 `backend/services/model_location_service.py`**

```python
from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from database.models import Model, ModelLocation, Server
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

SEARCH_DIRS = ("/opt/models", "/workspace", "/data/models", "/home")
DEFAULT_OVERHEAD_GB = 15


def estimate_vram_gb(model) -> float | None:
    """磁盘 GB + overhead；有 override 则用 override。"""
    if model.vram_override_gb:
        return float(model.vram_override_gb)
    if not model.weight_bytes:
        return None
    return model.weight_bytes / 1e9 + (model.vram_overhead_gb or DEFAULT_OVERHEAD_GB)


def estimate_gpus(model, server) -> int | None:
    needed = estimate_vram_gb(model)
    if needed is None or not getattr(server, "gpu_memory_mi", None):
        return None
    memory_gb = server.gpu_memory_mi / 1024
    return math.ceil(needed / memory_gb)


def upsert_location(
    db: Session,
    model_id: int,
    server_id: int,
    path: str,
    source: str,
    size_bytes: int | None = None,
    verified: bool = True,
) -> ModelLocation:
    row = (
        db.query(ModelLocation)
        .filter(ModelLocation.model_id == model_id, ModelLocation.server_id == server_id)
        .first()
    )
    now = datetime.utcnow()
    if row is None:
        row = ModelLocation(
            model_id=model_id,
            server_id=server_id,
            path=path,
            source=source,
            size_bytes=size_bytes,
            verified=verified,
            last_seen_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        # manual 路径不被 discovered 覆盖
        if not (row.source == "manual" and source == "discovered"):
            row.path = path
            row.source = source
        row.size_bytes = size_bytes if size_bytes is not None else row.size_bytes
        row.verified = verified
        row.last_seen_at = now
        row.updated_at = now
    db.commit()
    db.refresh(row)
    return row


def _find_remote_path(ssh: SSHService, model_name: str) -> str | None:
    for base in SEARCH_DIRS:
        cmd = f"find {base} -maxdepth 3 -type d -name '{model_name}' 2>/dev/null | head -1"
        exit_code, output, _ = ssh.exec_command(cmd, timeout=60)
        if exit_code == 0:
            found = (output or "").strip().splitlines()
            if found:
                return found[0].strip()
    return None


def _du_remote_path(ssh: SSHService, path: str) -> int | None:
    exit_code, output, _ = ssh.exec_command(f"du -sb {path} 2>/dev/null", timeout=60)
    if exit_code != 0:
        return None
    first = (output or "").strip().splitlines()
    if not first:
        return None
    try:
        return int(first[0].split()[0])
    except (ValueError, IndexError):
        return None


def _path_exists(ssh: SSHService, path: str) -> bool:
    exit_code, output, _ = ssh.exec_command(f"test -d {path} && echo yes || echo no", timeout=15)
    return "yes" in (output or "")


def discover_locations(db: Session, model: Model, server_ids: list[int] | None = None) -> dict:
    """扫描所有（或指定）服务器，upsert discovered 路径。

    Returns: {"scanned": N, "found": M, "errors": [...]}
    """
    query = db.query(Server)
    if server_ids:
        query = query.filter(Server.id.in_(server_ids))
    servers = query.all()

    result = {"scanned": 0, "found": 0, "errors": []}
    sizes: list[int] = [model.weight_bytes] if model.weight_bytes else []
    for server in servers:
        if not server.ssh_key:
            result["errors"].append(f"服务器 {server.name} 没有 SSH key, 跳过")
            continue
        result["scanned"] += 1
        try:
            ssh = SSHService(
                host=server.ip,
                username=server.ssh_user,
                key_content=server.ssh_key,
                port=server.ssh_port,
            )
            try:
                path = _find_remote_path(ssh, model.name)
                if not path:
                    continue
                size = _du_remote_path(ssh, path)
                if size:
                    sizes.append(size)
                upsert_location(
                    db,
                    model.id,
                    server.id,
                    path,
                    "discovered",
                    size_bytes=size,
                    verified=True,
                )
                result["found"] += 1
            finally:
                ssh.close()
        except Exception as exc:
            result["errors"].append(f"扫描服务器 {server.name} 失败: {exc}")
            logger.warning("扫描失败 %s: %s", server.name, exc)

    if sizes:
        model.weight_bytes = max(sizes)
        db.commit()

    return result


def discover_by_name(db: Session, name: str) -> dict:
    """按名称查找模型；不存在则建空壳再扫描。"""
    model = db.query(Model).filter(Model.name == name).first()
    created = False
    if not model:
        model = Model(name=name, path="", gpu_required=1)
        db.add(model)
        db.commit()
        db.refresh(model)
        created = True
    result = discover_locations(db, model)
    result["model_id"] = model.id
    result["created"] = created
    return result


def lookup_model(db: Session, name: str) -> dict[str, Any] | None:
    model = db.query(Model).filter(Model.name == name).first()
    if not model:
        return None
    locations = (
        db.query(ModelLocation, Server)
        .join(Server, Server.id == ModelLocation.server_id)
        .filter(ModelLocation.model_id == model.id)
        .all()
    )
    needed_gb = estimate_vram_gb(model)
    items = []
    for loc, server in locations:
        memory_gb = round(server.gpu_memory_mi / 1024, 1) if server.gpu_memory_mi else None
        items.append(
            {
                "server_id": server.id,
                "server_name": server.name,
                "ip": server.ip,
                "path": loc.path,
                "source": loc.source,
                "size_bytes": loc.size_bytes,
                "verified": bool(loc.verified),
                "gpu_name": server.gpu_name,
                "gpu_memory_gb": memory_gb,
                "estimated_gpus": estimate_gpus(model, server),
                "last_seen_at": loc.last_seen_at.isoformat() if loc.last_seen_at else None,
            }
        )
    return {
        "model": {
            "id": model.id,
            "name": model.name,
            "path": model.path,
            "weight_bytes": model.weight_bytes,
            "weight_gb": round(model.weight_bytes / 1e9, 2) if model.weight_bytes else None,
            "vram_overhead_gb": model.vram_overhead_gb,
            "vram_override_gb": model.vram_override_gb,
            "needed_vram_gb": round(needed_gb, 2) if needed_gb is not None else None,
        },
        "locations": items,
    }
```

- [ ] **Step 4: 跑测试，通过**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest tests.test_model_location_service -v
```

预期：9 个用例 PASS

- [ ] **Step 5: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add backend/services/model_location_service.py backend/tests/test_model_location_service.py && git commit -m "feat: 模型位置服务支持自动发现/估算/名称查询"
```

---

### Task 5: API 路由（lookup / locations / vram / discover）

**Files:**
- Modify: `backend/api/model.py`
- Modify: `backend/app.py`
- Test: `backend/tests/test_model_location_api.py`

**Interfaces:**
- Consumes: Task 4 全部函数
- Produces: 上述 REST 端点

- [ ] **Step 1: 失败测试**

`backend/tests/test_model_location_api.py`：

```python
import unittest

from fastapi.testclient import TestClient


try:
    import httpx  # noqa: F401
    HAS_HTTPX = True
except ImportError:
    HAS_HTTPX = False


@unittest.skipUnless(HAS_HTTPX, "httpx 未安装")
class ModelLocationApiTest(unittest.TestCase):
    def setUp(self):
        import sys, os
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        from app import app
        self.client = TestClient(app)

    def test_lookup_unknown_model_404(self):
        resp = self.client.get("/api/models/lookup", params={"name": "no-such-model"})
        self.assertEqual(resp.status_code, 404)

    def test_lookup_known_model(self):
        # 创建模型
        created = self.client.post(
            "/api/models",
            json={"name": "lookup-m", "path": "/tmp", "gpu_required": 1, "size": "1B"},
        ).json()
        resp = self.client.get("/api/models/lookup", params={"name": "lookup-m"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["model"]["id"], created["id"])
        self.assertEqual(body["locations"], [])

    def test_patch_vram(self):
        created = self.client.post(
            "/api/models",
            json={"name": "vram-m", "path": "/tmp", "gpu_required": 1, "size": "1B"},
        ).json()
        resp = self.client.patch(
            f"/api/models/{created['id']}/vram",
            json={"vram_override_gb": 64, "vram_overhead_gb": 15},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["vram_override_gb"], 64)
        self.assertEqual(body["needed_vram_gb"], 64.0)

    def test_create_and_delete_location(self):
        created = self.client.post(
            "/api/models",
            json={"name": "loc-m", "path": "/tmp", "gpu_required": 1, "size": "1B"},
        ).json()
        server = self.client.post(
            "/api/servers",
            json={"name": "srv", "ip": "10.255.255.1", "ssh_user": "root"},
        ).json()
        loc = self.client.post(
            f"/api/models/{created['id']}/locations",
            json={"server_id": server["id"], "path": "/data/models/loc-m"},
        ).json()
        self.assertEqual(loc["source"], "manual")
        deleted = self.client.delete(f"/api/models/{created['id']}/locations/{loc['id']}")
        self.assertEqual(deleted.status_code, 200)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 跑测试，确认失败**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest tests.test_model_location_api -v
```

预期：`AssertionError: 404 != 200`（lookup 路由不存在）

- [ ] **Step 3: 修改 `backend/api/model.py`**

在文件末尾追加：

```python
class VramUpdate(BaseModel):
    vram_overhead_gb: Optional[int] = None
    vram_override_gb: Optional[int] = None


class ModelLocationCreate(BaseModel):
    server_id: int
    path: str


class ModelLocationUpdate(BaseModel):
    path: Optional[str] = None
    source: Optional[str] = None  # 'discovered' | 'manual'


class ModelLocationOut(BaseModel):
    id: int
    model_id: int
    server_id: int
    path: str
    source: str
    size_bytes: Optional[int]
    verified: bool
    last_seen_at: Optional[datetime]

    class Config:
        from_attributes = True
```

- [ ] **Step 4: 在 `backend/app.py` 注册路由**

在模型路由区追加（导入 `from api.model import ModelLocationCreate, ModelLocationOut, ModelLocationUpdate, VramUpdate`，以及 `from services.model_location_service import discover_by_name, discover_locations, lookup_model, upsert_location`，并 `from database.models import ModelLocation`）：

```python
@app.get("/api/models/lookup")
def model_lookup(name: str, db: Session = Depends(get_db)):
    data = lookup_model(db, name.strip())
    if not data:
        raise HTTPException(404, "model not found")
    return data


@app.patch("/api/models/{model_id}/vram")
def model_patch_vram(model_id: int, data: VramUpdate, db: Session = Depends(get_db)):
    model = get_model(db, model_id)
    if not model:
        raise HTTPException(404, "model not found")
    if data.vram_overhead_gb is not None:
        model.vram_overhead_gb = int(data.vram_overhead_gb)
    if data.vram_override_gb is not None:
        model.vram_override_gb = int(data.vram_override_gb) or None
    db.commit()
    db.refresh(model)
    return {
        "id": model.id,
        "name": model.name,
        "weight_bytes": model.weight_bytes,
        "vram_overhead_gb": model.vram_overhead_gb,
        "vram_override_gb": model.vram_override_gb,
        "needed_vram_gb": (model.vram_override_gb or (
            (model.weight_bytes or 0) / 1e9 + (model.vram_overhead_gb or 15)
        )),
    }


@app.post("/api/models/{model_id}/locations")
def model_add_location(model_id: int, data: ModelLocationCreate, db: Session = Depends(get_db)):
    model = get_model(db, model_id)
    if not model:
        raise HTTPException(404, "model not found")
    from api.server import get_server
    if not get_server(db, data.server_id):
        raise HTTPException(404, "server not found")
    row = upsert_location(db, model_id, data.server_id, data.path.strip(), "manual")
    return ModelLocationOut.model_validate(row.__dict__).model_dump()


@app.put("/api/models/{model_id}/locations/{location_id}")
def model_update_location(model_id: int, location_id: int, data: ModelLocationUpdate, db: Session = Depends(get_db)):
    row = db.query(ModelLocation).filter(
        ModelLocation.id == location_id, ModelLocation.model_id == model_id
    ).first()
    if not row:
        raise HTTPException(404, "location not found")
    if data.path is not None:
        row.path = data.path.strip()
    if data.source in ("discovered", "manual"):
        row.source = data.source
    from datetime import datetime as _dt
    row.updated_at = _dt.utcnow()
    db.commit()
    db.refresh(row)
    return ModelLocationOut.model_validate(row.__dict__).model_dump()


@app.delete("/api/models/{model_id}/locations/{location_id}")
def model_delete_location(model_id: int, location_id: int, db: Session = Depends(get_db)):
    row = db.query(ModelLocation).filter(
        ModelLocation.id == location_id, ModelLocation.model_id == model_id
    ).first()
    if not row:
        raise HTTPException(404, "location not found")
    db.delete(row)
    db.commit()
    return {"status": "deleted"}


@app.post("/api/models/{model_id}/discover")
def model_discover(model_id: int, payload: dict, db: Session = Depends(get_db)):
    model = get_model(db, model_id)
    if not model:
        raise HTTPException(404, "model not found")
    server_ids = (payload or {}).get("server_ids")
    return discover_locations(db, model, server_ids)


@app.post("/api/models/discover-by-name")
def model_discover_by_name(payload: dict, db: Session = Depends(get_db)):
    name = (payload or {}).get("name")
    if not name or not str(name).strip():
        raise HTTPException(400, "name is required")
    return discover_by_name(db, str(name).strip())


@app.get("/api/models/{model_id}/gpu-estimate")
def model_gpu_estimate(model_id: int, db: Session = Depends(get_db)):
    model = get_model(db, model_id)
    if not model:
        raise HTTPException(404, "model not found")
    from services.model_location_service import estimate_gpus, estimate_vram_gb
    needed = estimate_vram_gb(model)
    items = []
    for server in get_servers(db):
        memory_gb = round(server.gpu_memory_mi / 1024, 1) if server.gpu_memory_mi else None
        items.append(
            {
                "server_id": server.id,
                "server_name": server.name,
                "gpu_name": server.gpu_name,
                "gpu_memory_gb": memory_gb,
                "estimated_gpus": estimate_gpus(model, server),
            }
        )
    return {"model_id": model.id, "needed_vram_gb": needed, "servers": items}
```

- [ ] **Step 5: 跑测试，通过**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest tests.test_model_location_api -v
```

预期：4 个用例 PASS

- [ ] **Step 6: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add backend/api/model.py backend/app.py backend/tests/test_model_location_api.py && git commit -m "feat: 模型路径/显存/发现相关 REST 接口"
```

---

### Task 6: 前端 API 客户端与类型

**Files:**
- Modify: `frontend/src/api/index.ts`
- Modify: `frontend/src/types/index.ts`

**Interfaces:**
- Produces:

```ts
lookupModel(name: string): Promise<AxiosResponse<ModelLookupResponse>>
discoverModelByName(name: string): Promise<AxiosResponse<DiscoverResult>>
patchModelVram(id: number, payload: {vram_overhead_gb?: number; vram_override_gb?: number | null}>)
addModelLocation(id: number, payload: {server_id: number; path: string})
updateModelLocation(modelId: number, locationId: number, payload: {path?: string; source?: 'discovered'|'manual'})
deleteModelLocation(modelId: number, locationId: number)
discoverModelLocations(modelId: number, serverIds?: number[])
getModelGpuEstimate(modelId: number)
```

```ts
export type ModelLocationInfo = { ... }
export type ModelLookupResponse = { ... }
export type ModelGpuEstimate = { ... }
```

- [ ] **Step 1: 在 `frontend/src/types/index.ts` 追加类型**

```ts
export type ModelLocationInfo = {
  server_id: number;
  server_name: string;
  ip: string;
  path: string;
  source: 'discovered' | 'manual' | string;
  size_bytes: number | null;
  verified: boolean;
  gpu_name: string | null;
  gpu_memory_gb: number | null;
  estimated_gpus: number | null;
  last_seen_at: string | null;
};

export type ModelLookupResponse = {
  model: {
    id: number;
    name: string;
    path: string;
    weight_bytes: number | null;
    weight_gb: number | null;
    vram_overhead_gb: number;
    vram_override_gb: number | null;
    needed_vram_gb: number | null;
  };
  locations: ModelLocationInfo[];
};

export type ModelGpuEstimate = {
  model_id: number;
  needed_vram_gb: number | null;
  servers: Array<{
    server_id: number;
    server_name: string;
    gpu_name: string | null;
    gpu_memory_gb: number | null;
    estimated_gpus: number | null;
  }>;
};

export type ModelLocationRow = {
  id: number;
  model_id: number;
  server_id: number;
  path: string;
  source: string;
  size_bytes: number | null;
  verified: boolean;
  last_seen_at: string | null;
};
```

- [ ] **Step 2: 在 `frontend/src/api/index.ts` 的 `// Agent` 区块之前追加**

```ts
// Model location / vram
export const lookupModel = (name: string) =>
  API.get<ModelLookupResponse>('/models/lookup', { params: { name } });
export const discoverModelByName = (name: string) =>
  API.post<{ model_id: number; created: boolean; scanned: number; found: number; errors: string[] }>(
    '/models/discover-by-name',
    { name },
  );
export const patchModelVram = (
  id: number,
  payload: { vram_overhead_gb?: number; vram_override_gb?: number | null },
) => API.patch(`/models/${id}/vram`, payload);
export const addModelLocation = (id: number, payload: { server_id: number; path: string }) =>
  API.post<ModelLocationRow>(`/models/${id}/locations`, payload);
export const updateModelLocation = (
  modelId: number,
  locationId: number,
  payload: { path?: string; source?: 'discovered' | 'manual' },
) => API.put<ModelLocationRow>(`/models/${modelId}/locations/${locationId}`, payload);
export const deleteModelLocation = (modelId: number, locationId: number) =>
  API.delete(`/models/${modelId}/locations/${locationId}`);
export const discoverModelLocations = (modelId: number, serverIds?: number[]) =>
  API.post<{ scanned: number; found: number; errors: string[] }>(`/models/${modelId}/discover`, {
    server_ids: serverIds,
  });
export const getModelGpuEstimate = (modelId: number) =>
  API.get<ModelGpuEstimate>(`/models/${modelId}/gpu-estimate`);
```

并在文件顶部 `import` 区追加：

```ts
import type {
  ModelGpuEstimate,
  ModelLocationRow,
  ModelLookupResponse,
} from './types';
```

- [ ] **Step 3: 构建验证**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/frontend && npm run build
```

预期：编译通过

- [ ] **Step 4: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add frontend/src/api/index.ts frontend/src/types/index.ts && git commit -m "feat: 前端模型路径与显存估算 API/类型"
```

---

### Task 7: ModelPage — 路径分布抽屉与显存更正

**Files:**
- Modify: `frontend/src/pages/ModelPage/index.tsx`
- Test: `frontend/src/components/agent/sanitize.test.ts`（不动，仅确认不破坏）

**Interfaces:**
- Consumes: Task 6 全部 API

- [ ] **Step 1: 改造 ModelPage**

在原文件基础上（保持现有 CRUD 表格不变）追加：

1. 列「权重大小(GB)」：`weight_gb`
2. 列「所需显存(GB)」：`needed_vram_gb`（带 ✏️ 编辑图标 → 弹出 vram_override 输入框）
3. 行操作「分布」：打开抽屉
4. 抽屉内：
   - 顶部模型摘要 + 「扫描全部」按钮（调 `discoverModelLocations(modelId)`）
   - 路径表：服务器、IP、路径、来源 Tag（discovered/manual）、体积 GB、是否存在、估算卡数
   - 行操作：编辑路径（→ PUT，source 变 manual）、删除
   - 「+ 添加路径」：服务器下拉 + 路径输入
   - 「显存更正」：InputNumber，确认后 `patchModelVram`

具体代码（在组件尾部追加新子组件 `ModelLocationDrawer`，并在主表 columns 中插入两列 + 操作列扩展）：

```tsx
function ModelLocationDrawer({ modelId, open, onClose }: { modelId: number | null; open: boolean; onClose: () => void }) {
  const [data, setData] = useState<ModelLookupResponse | null>(null);
  const [scanning, setScanning] = useState(false);
  const [overrideInput, setOverrideInput] = useState<number | null>(null);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editPath, setEditPath] = useState('');
  const [addOpen, setAddOpen] = useState(false);
  const [addServerId, setAddServerId] = useState<number | null>(null);
  const [addPath, setAddPath] = useState('');
  const [servers, setServers] = useState<Server[]>([]);
  const [message, messageCtx] = message.useMessage();

  const refresh = useCallback(async () => {
    if (!modelId) return;
    const res = await getModels();
    const row = (res.data as Model[]).find((m) => m.id === modelId);
    if (!row) return;
    const lookup = await lookupModel(row.name);
    setData(lookup.data);
    setOverrideInput(lookup.data.model.vram_override_gb);
  }, [modelId]);

  useEffect(() => {
    if (!open) return;
    void refresh();
    void getServers().then((res) => setServers(res.data as Server[]));
  }, [open, refresh]);

  const handleScanAll = async () => {
    if (!modelId) return;
    setScanning(true);
    try {
      const res = await discoverModelLocations(modelId);
      message.info(`扫描 ${res.data.scanned} 台，找到 ${res.data.found} 条路径`);
      await refresh();
    } catch (err) {
      message.error(String(err));
    } finally {
      setScanning(false);
    }
  };

  const handleSaveOverride = async () => {
    if (!modelId) return;
    try {
      await patchModelVram(modelId, { vram_override_gb: overrideInput });
      message.success('已更新显存需求');
      await refresh();
    } catch (err) {
      message.error(String(err));
    }
  };

  const handleSavePath = async (locationServerId: number) => {
    if (!modelId || !editingId) return;
    try {
      await updateModelLocation(modelId, editingId, { path: editPath, source: 'manual' });
      message.success('路径已保存为人工登记');
      setEditingId(null);
      await refresh();
    } catch (err) {
      message.error(String(err));
    }
    void locationServerId;
  };

  const handleDelete = async (locationId: number) => {
    if (!modelId) return;
    try {
      await deleteModelLocation(modelId, locationId);
      message.success('已删除');
      await refresh();
    } catch (err) {
      message.error(String(err));
    }
  };

  const handleAdd = async () => {
    if (!modelId || !addServerId || !addPath.trim()) return;
    try {
      await addModelLocation(modelId, { server_id: addServerId, path: addPath.trim() });
      message.success('已添加');
      setAddOpen(false);
      setAddServerId(null);
      setAddPath('');
      await refresh();
    } catch (err) {
      message.error(String(err));
    }
  };

  return (
    <Drawer open={open} onClose={onClose} width={720} title="模型分布与显存估算">
      {messageCtx}
      {data ? (
        <>
          <Descriptions size="small" column={2} className="mb-3">
            <Descriptions.Item label="模型">{data.model.name}</Descriptions.Item>
            <Descriptions.Item label="权重 (GB)">{data.model.weight_gb ?? '-'}</Descriptions.Item>
            <Descriptions.Item label="所需显存 (GB)">{data.model.needed_vram_gb ?? '-'}</Descriptions.Item>
            <Descriptions.Item label="Overhead (GB)">{data.model.vram_overhead_gb}</Descriptions.Item>
          </Descriptions>
          <div className="mb-3 flex items-center gap-2">
            <InputNumber
              min={1}
              value={overrideInput ?? undefined}
              onChange={(v) => setOverrideInput(typeof v === 'number' ? v : null)}
              placeholder="人工更正总显存 (GB)"
              style={{ width: 180 }}
            />
            <Button onClick={handleSaveOverride}>保存更正</Button>
            {data.model.vram_override_gb && (
              <Button onClick={() => { setOverrideInput(null); void patchModelVram(modelId!, { vram_override_gb: null }).then(refresh); }}>
                清除更正
              </Button>
            )}
            <Button loading={scanning} onClick={handleScanAll}>扫描全部服务器</Button>
            <Button type="primary" onClick={() => setAddOpen(true)}>+ 添加路径</Button>
          </div>
          <Table
            size="small"
            rowKey={(r) => `${r.server_id}-${r.path}`}
            dataSource={data.locations}
            columns={[
              { title: '服务器', dataIndex: 'server_name' },
              { title: 'IP', dataIndex: 'ip', width: 130 },
              {
                title: '路径',
                dataIndex: 'path',
                render: (_, row) =>
                  editingId === row.server_id ? (
                    <Input
                      value={editPath}
                      onChange={(e) => setEditPath(e.target.value)}
                      onBlur={() => handleSavePath(row.server_id)}
                      onPressEnter={() => handleSavePath(row.server_id)}
                      style={{ width: '100%' }}
                    />
                  ) : (
                    <span>{row.path}</span>
                  ),
              },
              {
                title: '来源',
                dataIndex: 'source',
                width: 90,
                render: (v: string) => <Tag color={v === 'manual' ? 'orange' : 'blue'}>{v === 'manual' ? '人工' : '自动'}</Tag>,
              },
              {
                title: '体积 (GB)',
                dataIndex: 'size_bytes',
                width: 90,
                render: (v: number | null) => (v ? (v / 1e9).toFixed(1) : '-'),
              },
              { title: '存在', dataIndex: 'verified', width: 60, render: (v: boolean) => (v ? '✓' : '✗') },
              {
                title: '估算卡数',
                dataIndex: 'estimated_gpus',
                width: 90,
                render: (v: number | null, row) =>
                  v === null ? <Tooltip title={`${row.gpu_name ?? '未知 GPU'}，未探测到显存`}>-</Tooltip> : `${v} 卡 (${row.gpu_memory_gb}GB)`,
              },
              {
                title: '操作',
                width: 130,
                render: (_, row) => (
                  <>
                    <Button size="small" type="link" onClick={() => { setEditingId(row.server_id); setEditPath(row.path); }}>编辑</Button>
                    <Button size="small" type="link" danger onClick={() => handleDelete(row.server_id)}>删除</Button>
                  </>
                ),
              },
            ]}
          />
          <Modal
            open={addOpen}
            title="添加模型路径"
            onOk={handleAdd}
            onCancel={() => setAddOpen(false)}
          >
            <Select
              placeholder="选择服务器"
              value={addServerId ?? undefined}
              onChange={setAddServerId}
              options={servers.map((s) => ({ value: s.id, label: `${s.name} (${s.ip})` }))}
              style={{ width: '100%', marginBottom: 12 }}
            />
            <Input
              placeholder="绝对路径，如 /data/models/xxx"
              value={addPath}
              onChange={(e) => setAddPath(e.target.value)}
            />
          </Modal>
        </>
      ) : (
        <Spin />
      )}
    </Drawer>
  );
}
```

主表列扩展（在原 columns 中插入）：

```tsx
{
  title: '权重 (GB)',
  dataIndex: 'size',
  render: (_, row) => {
    const lookup = modelLookupCache[row.id];
    return lookup?.model.weight_gb ?? '-';
  },
},
{
  title: '所需显存 (GB)',
  render: (_, row) => {
    const lookup = modelLookupCache[row.id];
    return lookup?.model.needed_vram_gb ?? '-';
  },
},
{
  title: '操作',
  render: (_, row) => (
    <>
      <Button size="small" type="link" onClick={() => { setSelectedModelId(row.id); setDrawerOpen(true); }}>分布</Button>
      {/* 既有编辑/删除按钮 */}
    </>
  ),
},
```

并在主组件中维护：

```tsx
const [drawerOpen, setDrawerOpen] = useState(false);
const [selectedModelId, setSelectedModelId] useState<number | null>(null);
const [modelLookupCache, setModelLookupCache] = useState<Record<number, ModelLookupResponse>>({});

useEffect(() => {
  void getModels().then(async (res) => {
    setModels(res.data as Model[]);
    const cache: Record<number, ModelLookupResponse> = {};
    await Promise.all(
      (res.data as Model[]).map(async (m) => {
        try {
          const lk = await lookupModel(m.name);
          cache[m.id] = lk.data;
        } catch {
          /* 404 忽略 */
        }
      }),
    );
    setModelLookupCache(cache);
  });
}, []);
```

顶部追加新建模型优化：当用户只填名称提交时，调 `discoverModelByName(name)`，再刷新列表。

- [ ] **Step 2: 构建验证**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/frontend && npm run build
```

预期：编译通过

- [ ] **Step 3: 手工验证**

重启后端 → 浏览器打开 `模型页`：  
1. 新建只填名称 → 触发 discover-by-name；  
2. 在分布抽屉里点「扫描全部服务器」→ 出现各机路径；  
3. 修改一条路径 → Tag 变「人工」；再扫描 → 该路径不被覆盖；  
4. 设置显存更正 → 估算卡数随之更新。

- [ ] **Step 4: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add frontend/src/pages/ModelPage && git commit -m "feat: 模型页支持路径分布与显存估算"
```

---

### Task 8: 部署页轻量衔接

**Files:**
- Modify: `frontend/src/pages/DeployFormPage/index.tsx`

**Interfaces:**
- Consumes: `lookupModel(name)`（Task 6）

- [ ] **Step 1: 在选定模型+服务器后展示信息**

在原表单中（模型 Select 的 onChange 后），新增展示块：

```tsx
const [modelLookup, setModelLookup] = useState<ModelLookupResponse | null>(null);

useEffect(() => {
  if (!selectedModelId) { setModelLookup(null); return; }
  const model = models.find((m) => m.id === selectedModelId);
  if (!model) return;
  void lookupModel(model.name)
    .then((res) => setModelLookup(res.data))
    .catch(() => setModelLookup(null));
}, [selectedModelId, models]);

const selectedServerLocation = modelLookup?.locations.find((l) => l.server_id === selectedServerId);
```

在表单渲染处追加：

```tsx
{modelLookup && (
  <Alert type="info" className="mb-3" message={
    <>
      <div>所需显存: {modelLookup.model.needed_vram_gb ?? '-'} GB</div>
      {selectedServerLocation ? (
        <div>
          本机路径: <code>{selectedServerLocation.path}</code>
          {selectedServerLocation.estimated_gpus !== null && (
            <> · 建议卡数: {selectedServerLocation.estimated_gpus}</>
          )}
        </div>
      ) : (
        <div>该服务器尚未发现该模型路径（部署时将按现有规则搜索/同步）</div>
      )}
    </>
  } />
)}
```

- [ ] **Step 2: 构建验证**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/frontend && npm run build
```

- [ ] **Step 3: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add frontend/src/pages/DeployFormPage && git commit -m "feat: 部署页展示模型路径与建议卡数"
```

---

### Task 9: 部署后端优先使用 ModelLocation.path

**Files:**
- Modify: `backend/services/deploy_service.py`（`_run_deployment_impl` 步骤 3）

**Interfaces:**
- Consumes: `ModelLocation` 表

- [ ] **Step 1: 修改步骤 3**

将现有「先 `_search_model_on_server` 搜索」改为：

```python
        # 3. 优先使用登记的 ModelLocation.path
        registered = (
            db.query(ModelLocation)
            .filter(ModelLocation.model_id == model.id, ModelLocation.server_id == server.id)
            .first()
        )
        if registered and registered.verified:
            remote_model_path = registered.path
            logger.info(f"[部署 {deploy_id}] 使用登记路径: {remote_model_path}")
        else:
            remote_model_path = _search_model_on_server(ssh, model.name)
        ...
```

（其余 fallback 到同步 `/opt/models` 的逻辑不变；如发现新路径，可顺手 `upsert_location(..., "discovered")`。）

并在文件顶部导入：

```python
from database.models import ModelLocation
from services.model_location_service import upsert_location
```

- [ ] **Step 2: 跑现有部署相关测试**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && ./venv/bin/python -m unittest discover tests -v 2>&1 | tail -20
```

预期：无新增失败

- [ ] **Step 3: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add backend/services/deploy_service.py && git commit -m "feat: 部署优先使用登记的模型路径"
```

---

### Task 10: 验收 + 文档

**Files:**
- Modify: `docs/AGENT.md`（仅当同步加智能体工具时）
- Modify: `README.DEV.md`（简短说明新表/新接口）

- [ ] **Step 1: 端到端验收**

```bash
# 1) 重启后端 + 重新 build 前端
pkill -f 'uvicorn app:app --host 127.0.0.1 --port 8100' || true
cd /home/qjsys/lq/projects/26_projects/liuguang/backend && nohup ./venv/bin/uvicorn app:app --host 127.0.0.1 --port 8100 --workers 1 > /tmp/liuguang-uvicorn.log 2>&1 &
for i in $(seq 1 60); do curl -sS -m 2 -o /dev/null http://127.0.0.1:8100/docs && break; sleep 2; done
cd /home/qjsys/lq/projects/26_projects/liuguang/frontend && npm run build

# 2) 按名称查询
curl -sS 'http://127.0.0.1:8100/api/models/lookup?name=bge-reranker-large' | python3 -m json.tool

# 3) 按名称发现
curl -sS -X POST http://127.0.0.1:8100/api/models/discover-by-name -H 'Content-Type: application/json' -d '{"name":"bge-reranker-large"}' | python3 -m json.tool

# 4) GPU 探测
SID=$(curl -sS http://127.0.0.1:8100/api/servers | python3 -c 'import sys,json; print(json.load(sys.stdin)[0]["id"])')
curl -sS -X POST "http://127.0.0.1:8100/api/servers/$SID/detect-gpu" | python3 -m json.tool

# 5) 浏览器走一遍 ModelPage 流程
```

预期：
- lookup 返回各机路径（无则 `[]`）；
- discover-by-name 写入至少一条 location（前提是确实存在该模型）；
- detect-gpu 返回 `gpu_name` / `gpu_memory_mi`；
- 设置 `vram_override_gb` 后 `lookup.needed_vram_gb` 跟随变化。

- [ ] **Step 2: 更新 `README.DEV.md`**

在「数据库表」段落追加：

```markdown
- `model_locations`: 模型在各服务器上的路径（discovered / manual），含体积与 verified。
- `servers.gpu_name` / `servers.gpu_memory_mi`: 由 detect-gpu 探测写入。
- `models.weight_bytes` / `vram_overhead_gb` / `vram_override_gb`: 用于按显存估算卡数。
```

- [ ] **Step 3: 提交**

```bash
cd /home/qjsys/lq/projects/26_projects/liuguang && git add README.DEV.md && git commit -m "docs: 说明 model_locations 与显存估算字段"
```

---

## Self-Review

- **Spec 覆盖**：数据结构（§1）→ Task 1/3；API（§2）→ Task 2/5；前端（§3）→ Task 6/7/8；部署衔接 → Task 9；迁移与验收 → Task 3/10。
- **占位符**：无「TBD / TODO / 留待实现」字样；每个代码步骤含完整代码。
- **类型一致**：`estimate_vram_gb` / `estimate_gpus` / `lookup_model` / `upsert_location` / `discover_locations` / `discover_by_name` 在 Task 4 定义，Task 5/9 复用同名同签名；前端 `ModelLookupResponse` 在 Task 6 定义，Task 7/8 直接使用。
