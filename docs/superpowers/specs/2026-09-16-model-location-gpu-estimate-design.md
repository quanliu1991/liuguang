# 模型多机路径与显存卡数估算 — 设计

日期：2026-09-16  
状态：待用户审阅  
范围：数据结构、API、发现流程、前端与迁移；部署页轻量衔接；智能体只读工具可选同批

## 背景与目标

同一模型在不同服务器上的路径不同。用户希望：

1. **只输入模型名称**，即可获得该模型在各服务器上的路径；
2. 根据模型**磁盘占用（GB）+ 15GB**，按各服务器 GPU 单卡显存估算所需卡数，并支持**人工更正**总显存需求。

路径维护采用：**自动发现 + 人工覆盖**。GPU 型号/显存通过 **SSH `nvidia-smi` 自动探测**。

## 现状差距

- `Model` 仅有全局唯一 `path` + 手动 `gpu_required`；
- 部署时用模型名在目标机搜索，找不到再同步到 `/opt/models/{name}`；
- `Server` 无 GPU 型号/单卡显存字段；
- 无「名称 → 多机路径」查询，无基于磁盘体积的卡数估算。

## 方案选择

采用独立表 `ModelLocation` + 估算服务（方案 A），不使用 JSON 塞字段，也不做纯运行时现查。

## 数据结构

### Model（扩展）

| 字段 | 说明 |
|------|------|
| `id` / `name` | 保持；`name` 全局唯一，查询入口 |
| `path` | **可选**中心源路径，仅用于远端缺失时同步；不再表示各服务器路径 |
| `key_path` | 不变 |
| `weight_bytes` | 自动：各 location 中最大的 `size_bytes`（或中心源 `du`） |
| `vram_overhead_gb` | 默认 **15** |
| `vram_override_gb` | 人工更正的总显存需求（GB）；有值则估算用它 |
| `gpu_required` | 兼容保留；新逻辑以估算结果为准 |
| `size` | 展示标签（如 `35B`），不参与估算 |

### ModelLocation（新表）

| 字段 | 说明 |
|------|------|
| `id` | PK |
| `model_id` + `server_id` | 联合唯一 |
| `path` | 该服务器绝对路径 |
| `source` | `discovered` \| `manual` |
| `size_bytes` | `du` 结果，可空 |
| `verified` | 最近一次检查路径是否存在 |
| `last_seen_at` / `updated_at` | 时间戳 |

规则：

- `source=manual`：扫描**不覆盖** `path`，可刷新 `size_bytes` / `verified`；
- `source=discovered`：扫描可更新 path / size；
- 同名多机：多行 location。

### Server（增补）

| 字段 | 说明 |
|------|------|
| `gpu_name` | 如 `NVIDIA A800-SXM4-80GB` |
| `gpu_memory_mi` | 单卡显存 MiB |
| `gpu_count` | 已有，继续探测刷新 |

### 估算公式

```
needed_gb = vram_override_gb
         OR (weight_bytes / 1e9 + vram_overhead_gb)

cards(server) = ceil(needed_gb / (gpu_memory_mi / 1024))
```

无 `gpu_memory_mi` 时：`estimated_gpus = null`，并提示未探测到显存。

## API

### 按名称查询

`GET /api/models/lookup?name={name}`

返回模型摘要 + `locations[]`（含服务器信息、路径、source、体积、GPU 型号/显存、`estimated_gpus`）。

- 模型不存在 → 404  
- 存在但无 location → `locations: []`，仍返回 `needed_vram_gb`（若可算）

### 路径维护

| 方法 | 用途 |
|------|------|
| `POST /api/models/{id}/locations` | 人工登记/覆盖（`source=manual`） |
| `PUT /api/models/{id}/locations/{location_id}` | 改 path；可将 `source` 设回 `discovered`（之后允许扫描覆盖） |
| `DELETE /api/models/{id}/locations/{location_id}` | 删除位置记录 |
| `POST /api/models/{id}/discover` | 对全部或指定 `server_ids` SSH 扫描 |
| `POST /api/models/discover-by-name` | `{ "name": "..." }`；无模型则创建空壳再扫 |

扫描：在既有目录（`/opt/models`、`/workspace`、`/data/models`、`/home` 等）`find` 目录名 = `model.name`，`du -sb` 写体积；更新 `Model.weight_bytes = max(locations.size_bytes)`。

### 显存与 GPU

| 方法 | 用途 |
|------|------|
| `PATCH /api/models/{id}/vram` | 改 overhead / override |
| 扩展 `POST /api/servers/{id}/detect-gpu` | 写入 `gpu_name`、`gpu_memory_mi`、`gpu_count` |
| `GET /api/models/{id}/gpu-estimate` | 各服务器估算卡数表 |

### 部署衔接（行为约定）

选服务器后优先用该机 `ModelLocation.path`；没有则沿用现有「搜索 → 否则同步到 `/opt/models/{name}`」。GPU 多选可默认建议前 `estimated_gpus` 张空闲卡（完整 UX 可二期）。

### 探测时机

- 服务器健康检查 / `detect-gpu` 刷新 GPU 元数据；
- 模型页「刷新路径」触发扫描；**首版不做定时全网扫描**。

## 前端

- 模型列表：名称、权重 GB、所需显存、查看分布 / 扫描；
- 详情抽屉：各服务器路径表 + 编辑（变 manual）/ 删除 / 重扫；
- 人工更正：`vram_override_gb`；清空则回到磁盘 GB+15；
- 新建：可只填名称后 `discover-by-name`；中心源 `path` 改为可选；
- 部署页：展示该机路径与建议卡数（轻量）。

## 智能体（可选同批）

- 只读：`lookup_model_locations`、`estimate_model_gpus`；
- 变更仍需确认提案（路径覆盖、改 override）。

## 迁移

1. `Model` 增加可空列：`weight_bytes`、`vram_overhead_gb`（默认 15）、`vram_override_gb`；
2. `Server` 增加可空列：`gpu_name`、`gpu_memory_mi`；
3. 建表 `model_locations`；
4. **不**自动把旧全局 `Model.path` 写成所有服务器 location；
5. `gpu_required` 保留兼容，新 UI 以估算为准。

## 非目标（首版）

- 按量化精度细分公式；
- 改变现有跨机同步策略；
- 定时全网扫描；
- 修改 template_registry 文件。

## 验收标准

1. 只输入模型名可返回各服务器路径（无则空列表）；
2. 扫描能发现并写入；`manual` 路径不被覆盖；
3. 有磁盘体积时：`needed = GB + 15`，按各机显存算出卡数；
4. 设置 `vram_override_gb` 后估算跟随更正。

## 实现顺序建议

1. DB 迁移 + Server GPU 探测字段  
2. ModelLocation CRUD + discover 服务  
3. lookup / gpu-estimate API  
4. ModelPage UI  
5. 部署页轻量衔接  
6. （可选）智能体只读工具  
