# 模型多机路径与显存卡数估算

## 背景

- 同一个模型可能同时存在于多台服务器的不同路径（`/opt/models`、`/data/models`、`/workspace/...`），此前系统只用 `Model.path` 一个字段，无法表达"该模型在哪台机器的哪个路径"。
- 部署时对卡数的判断依赖 `Model.gpu_required` 这个静态字段，与模型权重、单卡显存完全脱钩，新增机型（A800/H800/H100 等）就要重新手工维护。
- 用户希望"磁盘占用（GB）+15GB+人工更正"作为显存估算公式。

## 方案（Scheme A）

新增独立的 `ModelLocation` 表登记 (model_id, server_id, path)，并在 `Server`/`Model` 上加显存元数据；部署时优先读取登记路径，未登记再走 SSH 搜索，最后回退到 `/opt/models` 同步。

### 数据结构

```text
Server
  + gpu_name            VARCHAR(120)   -- nvidia-smi 探测
  + gpu_memory_mi       INTEGER        -- 单卡显存 MiB

Model
  + weight_bytes        INTEGER        -- 权重字节（来自登记或人工）
  + vram_overhead_gb    INTEGER = 15   -- 推理额外开销
  + vram_override_gb    INTEGER        -- 人工更正（设了就忽略上面两项）

ModelLocation (new)
  id, model_id, server_id, path
  source     discovered|manual
  size_bytes
  verified   0|1
  last_seen_at, updated_at
```

### 卡数估算公式

```text
needed_gb = vram_override_gb
            OR (weight_bytes / 1e9 + vram_overhead_gb)
cards     = ceil(needed_gb / (gpu_memory_mi / 1024))
```

`gpu_memory_mi` 缺失时返回 `cards: null`，前端提示"请先 detect-gpu"。

### 部署链路（`deploy_service._run_deployment_impl`）

1. 查 `ModelLocation(model_id, server_id)`，命中且 `test -d` 通过 → 直接使用，并刷新 `last_seen_at`/`verified`。
2. 否则按 `REMOTE_MODEL_SEARCH_DIRS` SSH 搜索（`find -maxdepth 3 -type d -name <model>`），命中即登记为 `discovered`。
3. 仍未找到 → 同步本地 `model.path` 到 `/opt/models/<name>`（原行为）。

## REST API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/models/lookup?name=` | 按模型名查 Model + locations |
| GET | `/api/models/{id}/locations` | 列出登记位置 |
| POST | `/api/models/{id}/locations` | 登记位置 `{server_id, path, source?, size_bytes?}` |
| PUT | `/api/models/{id}/locations/{lid}` | 更新路径 |
| DELETE | `/api/models/{id}/locations/{lid}` | 删除登记 |
| POST | `/api/models/{id}/discover?server_id=` | 在指定服务器常见目录搜索并登记 |
| POST | `/api/models/discover-by-name?name=` | 在所有服务器上搜索 |
| PATCH | `/api/models/{id}/vram` | 更新 weight_bytes/overhead/override |
| GET | `/api/models/{id}/gpu-estimate?server_id=` | 卡数估算 |
| POST | `/api/servers/{id}/detect-gpu` | （扩展）同时写入 gpu_name / gpu_memory_mi |

## 前端

- **模型管理页**：操作列新增"分布"，打开抽屉可查看已登记位置、卡数估算、登记新位置、重探测、删除、修改显存参数。
- **部署表单页**：选择模型时若已选服务器，调用 `getModelLocations` + `getModelGpuEstimate`，在 `Form.Item extra` 中显示"本机已登记: <path> · 预估 N 卡 / 需 XGB"。

## 测试

- `backend/tests/test_gpu_meta_service.py`：GPU 探测输出解析 / 失败回退。
- `backend/tests/test_model_location_service.py`：估算公式（override 优先 / weight+overhead / 单卡显存未知）。
- `backend/tests/test_agent_api.py`：SSE 长连接增加空闲超时（默认 300s，测试中设 1s），避免 TestClient 挂死。

## 后续工作（不在本次范围）

- 部署成功后自动调用 `upsert_location` 把同步到的 `/opt/models/<name>` 写入登记。
- `container_scan_service` 扫描时自动 upsert `discovered` 类型 location。
- 智能体工具 `prepare_*` 系列覆盖 model location 增删改。
