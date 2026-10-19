# 流光 v0.0.6 需求文档（PRD）

| 项 | 值 |
|---|---|
| 文档版本 | 1.0 |
| 日期 | 2026-10-19 |
| 基线版本 | v0.0.5（tag `v0.0.5` = commit `cc8b454`，2026-10-19 10:21） |
| 方法 | 证据驱动：全部需求可追溯至可复现命令（附录 A），未采信已滞后的 README/CHANGELOG |
| 状态 | 待评审 |

---

## 1. 版本主题

**「部署之后：让服务可找、可连、可托付。」**

用户已经用脚投票：56 条真实对话中约 39% 在查资源清单、12.5% 在索要第三方连接信息；当天 HTTP 流量的 65% 是监控轮询、34% 是智能体对话；而 10 月运维日志里 6,620 条错误中约 90% 来自对不可达服务器的反复轮询。v0.0.6 不加新板块，专注把"部署完成之后"的四件事做成产品能力：**找到服务、拿到连接信息、部署不卡死、监控不吵死**。

---

## 2. 证据基线

四类一手证据（全部只读采集，命令与完整输出见附录 A）：

| 证据源 | 关键数字 | 含义 |
|---|---|---|
| 生产库 `backend/deploy_platform.db` | 20 部署（19 running）；9 月 5 个、10 月 15 个；15 个标准档案全部 `source=sediment` 且 `is_locked=0` | 平台在加速被采用；沉淀机制在工作，但尚无人锁定档案 |
| 同上 | 智能体动作：undeploy 8/8 成功；deploy 4 成功 / 4 失败；`turn.failed` 4 次（2 次 `deployment 55 not found`、1 次 `timed out`、1 次 SSH 22 端口不通） | 部署链路的可等待性/超时是最大失败源 |
| 同上 | `deployments.api_key`：6 条已设置 / 14 条为空；`servers` 表无 `last_seen` 字段 | 连接信息半缺失；服务器健康无时间戳 |
| 7 个时间点备份（10/08–10/16） | deployments 14→22（现 20，含下线删除）；conversations 8→13；messages 66→108 | 使用量一个月翻倍；下线会删记录（8 次成功 undeploy） |
| 56 条真实用户消息（人工编码，附录 D） | 资源查询 ~15 条；连接信息/接入 7 条；调用观测 4 条；卡死投诉 5 条；明文 root 密码 1 条 | "哪台服务器还有空闲显卡"被问 7 遍；"给出 ip 和端口"被问 4 遍 |
| nginx `access.log`（当日 00:00–11:41） | 4,334 请求，0 个 5xx；`/api/code-audit/monitor` 2,819 次（65%）；agent SSE 1,488 次（34%） | 平台最重负载是监控轮询 + 智能体，且 code-audit 页面无任何文档 |
| journalctl（10/01 起） | ERROR 共 6,620 条；SSH 连接超时 2,263 + 端口不通 874 + 认证失败 46；数字孪生采集失败 2,064+797；容器扫描失败 236 | 死服务器被三个子系统无退避地反复轮询，是日志噪音的绝对主因 |
| git 历史 | 09-16 以来 22 条 `fix:` 提交（复跑核对值；曾误记 23）；v0.0.5 提交含 316 项 pytest 通过 | 回归预防流程已成型，需保持 |

---

## 3. 需求列表

优先级采用 MoSCoW；Reach 取自实测（消息条数 / 调用量 / 日志条数）。每条需求的验收标准映射到 [backend/tests/](../backend/tests/) 现有 pytest 或可执行 curl 检查，缺则注明需新增的测试用例。

### R1 服务目录与连接信息卡（MUST）

- **用户故事**：作为第三方平台接入方，我拿到模型服务名后，能在 30 秒内复制 `base_url`、`model_name`、可选 `api_key`，而不用在对话里反复追问。
- **证据**：消息 102「给我可用的DeepSeek-V4-Flash 信息，用于其他平台调用」、104「给我提供一下连接的信息」、106「不需要key 认证密钥吗」、110/111「我希望已有的这个 DeepSeek-V4-Flash 可以正常使用」（跨两天追问两次）；`deployments` 表 14/20 条 `api_key` 为空。
- **方案要点**：
  - 部署列表页（`frontend/src/pages/DeployListPage/`）与智能体 `list_deployments` 输出中提供统一"连接卡"：`http://<ip>:<port>/v1`、`model_name`（served-model-name）、协议、健康探测 URL；`api_key` 缺失时明确标注「未设置（内网直连）」。
  - 支持在部署后补填/轮换 `api_key` 并透传到容器环境变量（vLLM `--api-key` / `VLLM_API_KEY`）。
- **验收标准**：
  1. `curl -s /api/deployments | jq '.[0] | has("base_url"), has("model_name")'` 返回 true（响应字段以实际 API 契约为准）。
  2. 新增 `backend/tests/test_connection_card.py`：给定含/不含 api_key 的部署，序列化输出包含上述字段且 api_key 打码显示。
  3. 智能体端到端：问「给出 X 模型的连接信息」不再需要多轮澄清（新增 agent 测试用例）。
- **负责模块**：`backend/api/deploy.py`、`backend/services/deploy_service.py`、`frontend/src/pages/DeployListPage/`、`backend/services/agent/tools/registry.py`。

### R2 SSH 失败熔断与服务器健康时间戳（MUST）

- **用户故事**：作为运维者，一台服务器下线后，平台应自动标记并降低探测频率，而不是每分钟在同一台死机上刷出上百条超时错误。
- **证据**：10 月 journal ERROR 6,620 条，其中 SSH 超时 2,263、端口不通 874、认证失败 46；数字孪生对同一批 IP 再刷 2,064+797 条；`servers` 表只有 `status` 字符串，无 `last_seen_at`/失败计数；对话 15 的 `turn.failed` 即因 10.20.152.90 端口 22 不通。
- **方案要点**：
  - `ssh_service` 连续 N 次（建议 3）失败后将服务器标记 `unreachable`，指数退避（如 1min→5min→15min 封顶）后再试；成功即恢复。
  - `servers` 表新增 `last_seen_at`、`consecutive_failures` 列（SQLite `ALTER TABLE ADD COLUMN`，非破坏性）。
  - 数字孪生 / 容器扫描 / GPU 状态采集共用同一熔断状态，UI（服务器列表、数字孪生页）展示「不可达 · 上次成功 12 分钟前」。
- **验收标准**：
  1. 新增 `backend/tests/test_ssh_circuit_breaker.py`：mock 连续失败 3 次后第 4 次不再发起连接；恢复成功后计数清零。
  2. 冒烟：拔掉一台测试机网线 30 分钟，`journalctl -u liuguang.service --since <t> | grep -c "SSH 连接失败"` 相比现状下降 ≥ 80%（现状基线见附录 A.4）。
  3. `sqlite3 backend/deploy_platform.db "SELECT ip, last_seen_at FROM servers"` 全部非空。
- **负责模块**：`backend/services/ssh_service.py`、`digital_twin_service.py`、`container_scan_service.py`、`backend/database/models.py`、`frontend/src/pages/`（服务器与孪生页）。

### R3 部署进度防卡死与分级超时（MUST）

- **用户故事**：作为部署者，大模型同步耗时长是正常的，但平台要在每个阶段给出可预期的超时与明确的失败原因，绝不出现「卡在 90% 十小时」。
- **证据**：消息 49「为啥卡住了，卡10个小时了」；消息 51/54/55 三次粘贴卡在 90%「正在启动容器...」的界面；消息 59 质疑「部署失败有因为超时而导致的吗……传镜像和模型确实需要很多时间」；`agent_actions` 中 4 次 deploy 失败均停在 `await_ready: true` 的 pending；`turn.failed` 含 `timed out`。
- **方案要点**：
  - 部署各阶段（rsync 模型 / 拉镜像 / 启动 / 就绪探测）独立超时：模型同步按体积估算（`weight_bytes` 已有），就绪探测设上限（建议 10 分钟）并显示倒计时。
  - 超时后部署置 `failed` 并写明阶段与原因；智能体动作轮询同步终止，不再悬挂。
  - 部署详情提供「卡住时可以做什么」：查看容器日志按钮（`get_logs` 工具已存在，16 次调用验证过需求）。
- **验收标准**：
  1. 新增 `backend/tests/test_deploy_stage_timeout.py`：mock 就绪探测永不过关，10 分钟（测试中缩短）后部署状态为 `failed` 且 `progress.message` 包含阶段名。
  2. 复跑历史卡死场景（同端口冲突 + stopped 旧部署）：不再产生悬挂的 pending 动作（agent 测试）。
  3. 回归：`pytest backend/tests/ -q` 全绿（现有 316 项不回退）。
- **负责模块**：`backend/services/deploy_service.py`、`backend/services/agent/action_executor.py`、`frontend/src/components/DeploymentProgressModal.tsx`。

### R4 code-audit 监控配置与文档化（SHOULD）

- **用户故事**：作为值班者，新增/下线一个服务后监控自动跟上，且这个页面出现在文档里——它今天承载了 65% 的流量却无人知晓它叫什么。
- **证据**：`/api/code-audit/monitor` 当日 2,819 次调用（占 65%），README/docs 均未提及；[backend/config/code_audit_monitor.json](../backend/config/code_audit_monitor.json) 硬编码 27+ 个 URL：含未注册 IP `10.20.152.50`，且缺 10/13 新增的服务器 `10.20.152.134` 与 `.118`、`.90`；配置改动需重启服务。
- **方案要点**：
  - 监控目标默认从 `deployments`（running）派生 `http://ip:port`，JSON 仅存例外与 Grafana 模板；支持配置热加载（mtime 检测即可）。
  - 在 README 补「服务监控」一节（含 `/code-audit` 页面说明）。
- **验收标准**：
  1. 新增/下线一个部署后（不重启服务）60 秒内 `curl -s /api/code-audit/monitor` 的服务列表随之变化（pytest 用 fake 部署验证派生逻辑）。
  2. `grep -rn "code-audit" README.md` 非空。
- **负责模块**：`backend/services/code_audit_monitor_service.py`、`backend/config/code_audit_monitor.json`、`README.md`。

### R5 对话与存储中的凭据治理（SHOULD）

- **用户故事**：作为管理员，用户在对话里粘贴服务器密码后，密码不应永久明文留在消息与审计记录里。
- **证据**：消息 98 明文包含 `添加服务器10.20.152.134 root 6@58_SUIVZXrRNev`（root 密码），已持久化于 `agent_messages` 与 `agent_audit_logs`；`servers.ssh_password` 明文存储；现有 `redaction.py` 仅作用于发给 LLM 的内容。
- **方案要点**：
  - 消息入库前套用密码模式识别（`redaction.py` 扩展），审计日志同样脱敏；历史数据提供一次性清理脚本（备份先行）。
  - 展示层对 `ssh_password` 一律打码（这已是部分现状，补齐消息侧）。
- **验收标准**：新增 `backend/tests/test_message_redaction.py`：含密码格式的消息入库后原文不可检索（存脱敏版）；`sqlite3 ... "SELECT COUNT(*) FROM agent_messages WHERE content LIKE '%SUIV%'"` 归零（清理脚本执行后）。
- **负责模块**：`backend/services/agent/redaction.py`、`conversation` 持久化路径、`backend/scripts/`（清理脚本）。

### R6 调用方可观测（COULD）

- **用户故事**：作为模型负责人，我能回答「哪些应用在调它、最近一次调用是什么时候」。
- **证据**：消息 75/77/86/88 四次追问调用情况与最近调用时间；当前平台无任何调用侧指标；Grafana/Prometheus 已存在于环境（`code_audit_monitor.json` 引用了 Grafana 面板模板）。
- **方案要点**：优先做「最近一次成功探测时间 + 探测来源聚合」（`service_probe_service` 已有探测数据可落库），次选接 vLLM `/metrics`。
- **验收标准**：`GET /api/deployments/{id}` 返回 `last_probe_at`；智能体能直接回答「最近调用是什么时候」。
- **负责模块**：`backend/services/service_probe_service.py`、`code_audit_monitor_service.py`。

### R7 回归预防流程（SHOULD，流程需求）

- **证据**：09-16 以来 22 条 `fix:` 提交；v0.0.5 提交说明明确「316 passed / flake8 清零 / tsc 0 错误」——这套门槛是这一个多月质量回升的直接原因（容器扫描 7 连修后稳定）。
- **要求**：v0.0.6 每个 bugfix 附回归测试；发布前 pytest 数量单调不减、flake8/tsc 清零；PR 描述附 `pytest -q` 尾行输出。
- **验收**：CI/发布检查清单含这三项。

### R8 文档同步（SHOULD）

- **证据**：漂移清单见附录 B——README 仍写 `das-start`（代码已于 09-22 改为 `docker run`）、端口写 8000（实际 8100）、CHANGELOG 停在 v0.0.1、路线图多项与代码不符（附录 C）。
- **要求**：随 v0.0.6 发布更新 README（部署方式、端口、监控页）与 CHANGELOG（补 v0.0.2–v0.0.6 摘要，可从 git log 生成）。
- **验收**：附录 B 清单全部勾销。

---

## 4. 非目标（本版明确不做）

1. **平台级登录/多租户**：内网无鉴权是既定架构（docs/AGENT.md 声明），R1/R5 只做凭据展示与脱敏。
2. **PostgreSQL / K8s 迁移**：SQLite + docker run 运行良好（20 部署 0 个 5xx），不动。
3. **部署自动重启、镜像预热、多仓库**：README 老路线图项，无使用证据支撑（附录 C），延后。
4. **WebSocket 替换 SSE**：SSE 稳定（当日 1,488 次连接 0 错误），不做技术替换。

## 5. 质量属性需求（从 fix 历史归纳，均需保持）

| 属性 | 来源事件 | v0.0.6 约束 |
|---|---|---|
| SSE 长连接不挂死 | `c02a1cb`（TestClient 挂死）、`b5c17f9`（关机卡 10s） | 新增长连接必须带空闲超时；systemd `TimeoutStopSec=10` 不回退 |
| 数据库防呆与备份 | `56738ea`（拒绝静默新建空库 + 启动备份） | R2 的 `ALTER TABLE` 走启动迁移路径，失败要拒绝启动而非静默跳过；`backend/backups/` 机制保持 |
| 扫描与真实容器一致 | `ad6922a`/`4d0ac8c`/`2aa0b52`（三连修） | R4 改动不得绕过扫描结果作为事实源的原则 |
| 智能体确定性执行 | 多次 fix（LLM 不拼接命令） | R1/R6 新能力只能走白名单工具 + ActionExecutor，禁止 LLM 拼接 |

## 6. 迁移与兼容约束

- 线上 7 台服务器 19 个 running 容器、生产 SQLite（3.1MB）：R2 的表变更仅 `ADD COLUMN`（带默认值），发布前自动备份已有机制兜底。
- 发布验证（复用 `.cursor/skills/restart-liuguang`）：
  1. `systemctl is-active liuguang.service` → `active`
  2. `curl -sf -o /dev/null -w '%{http_code}' http://127.0.0.1:8100/api/servers` → 200
  3. `curl -sf -o /dev/null -w '%{http_code}' http://127.0.0.1/` → 200
  4. 发布后 24h：`journalctl -u liuguang.service --since <发布时刻> | grep -c ERROR` 相比前 24h 显著下降（R2 生效的直接证据）。
- 历史数据：`agent_messages` 密码清理脚本必须先跑 `backend/backups/` 手动快照。

## 7. 风险清单

| 风险 | 概率/影响 | 缓解 |
|---|---|---|
| 熔断误判偶发抖动的服务器，资源视图"消失" | 中/中 | N=3 连续失败阈值 + UI 明示「不可达≠已下线」+ 手动"立即重试" |
| api_key 透传改变容器行为，影响 14 个无 key 的存量服务 | 低/高 | 仅对显式补填 key 的部署生效，存量不动 |
| 监控目标派生后，`10.20.152.50` 等非注册目标丢失 | 中/低 | JSON 保留 `extra_targets` 白名单 |
| 就绪超时阈值设短，大模型首次加载被误杀 | 中/高 | 按 `weight_bytes` 分档（如 ≥60GB 给 20 分钟），超时只置 failed 不删容器，可一键重试 |
| 消息脱敏误伤正常内容（如含 `@` 的报错串） | 低/低 | 仅匹配高置信模式（password/密码上下文 + 强口令特征），误脱敏可接受（宁枉勿纵） |

---

## 附录 A：证据命令与输出（交付前复跑核对）

### A.1 数据库现状

```bash
sqlite3 backend/deploy_platform.db "SELECT status, COUNT(*) FROM deployments GROUP BY status;"
# running|19  stopped|1

sqlite3 backend/deploy_platform.db "SELECT strftime('%Y-%m', created_at), COUNT(*) FROM deployments GROUP BY 1;"
# 2026-09|5  2026-10|15

sqlite3 backend/deploy_platform.db "SELECT source, is_locked, COUNT(*) FROM standard_profiles GROUP BY 1,2;"
# sediment|0|15

sqlite3 backend/deploy_platform.db "SELECT action_type, status, COUNT(*) FROM agent_actions GROUP BY 1,2;"
# undeploy|succeeded|8  deploy|failed|4  deploy|succeeded|4  create_server|succeeded|1  update_model|succeeded|1

sqlite3 backend/deploy_platform.db "SELECT event, status, COUNT(*) FROM agent_audit_logs GROUP BY 1,2;"
# tool.started||229  action.confirmed|confirmed|18  action.proposed|proposed|18  action.executed|succeeded|12  turn.failed|error|4

sqlite3 backend/deploy_platform.db "SELECT substr(replace(summary,char(10),' '),1,120) FROM agent_audit_logs WHERE event='turn.failed';"
# {"error": "deployment 55 not found"} ×2
# {"error": "timed out"}
# {"error": "[Errno None] Unable to connect to port 22 on 10.20.152.90"}

sqlite3 backend/deploy_platform.db "SELECT CASE WHEN api_key IS NULL OR api_key='' THEN 'empty' ELSE 'set' END, COUNT(*) FROM deployments GROUP BY 1;"
# empty|14  set|6

sqlite3 backend/deploy_platform.db "SELECT role, COUNT(*) FROM agent_messages GROUP BY role;"
# assistant|52  user|56
```

### A.2 备份趋势（10/08 → 现在）

```bash
for f in backend/backups/deploy_platform-*.db; do echo -n "$f deployments="; sqlite3 "$f" "SELECT COUNT(*) FROM deployments"; done
# 1008T033425Z=14  1008T053933Z=14  1008T070557Z=14  1008T105919Z=16
# 1009T070243Z=16  1013T032849Z=20  1016T083944Z=22  → 现库 20（8 次 undeploy 删记录所致）
# conversations 8→13；agent_messages 66→108；standard_profiles 表 10/08 前三份备份中不存在（v0.0.5 新增）→ 11（10/13）→ 15（现）
```

### A.3 nginx（当日 00:00–11:41，4,334 请求 0 个 5xx）

```bash
awk '{print $7}' /var/log/nginx/access.log | sed 's/?.*//' \
 | sed -E 's#/api/agent/conversations/[0-9]+#/api/agent/conversations/{id}#; s#/api/deployments/[0-9]+#/api/deployments/{id}#' \
 | sort | uniq -c | sort -rn | head -5
# 2819 /api/code-audit/monitor
#  746 /api/agent/conversations/{id}/stream
#  742 /api/agent/conversations/{id}/events
#   10 /api/agent/conversations
#    5 /api/agent/conversations/{id}
```

### A.4 journalctl 错误聚类（10/01 起，需 sudo）

```bash
sudo journalctl -u liuguang.service --since "2026-10-01" --no-pager | grep -c ERROR   # 6620
sudo journalctl -u liuguang.service --since "2026-10-01" --no-pager | grep -B2 ERROR \
 | grep -oE "(WARNING|ERROR).{0,130}" | sed 's/[0-9]\+/N/g' | sort | uniq -c | sort -rn | head -6
# 2263 ERROR:services.ssh_service:SSH 连接失败: N.N.N.N - timed out
# 2064 ERROR:services.digital_twin_service:采集 N-LN-N卡 失败: timed out
#  874 ERROR:services.ssh_service:SSH 连接失败: N.N.N.N - [Errno None] Unable to connect...
#  714 ERROR:services.digital_twin_service:采集 ... Unable to connect ...
#  188 ERROR:services.container_scan_service:扫描服务器 N-LN-N卡 失败: timed out
#   97 ERROR:services.ssh_service:docker inspect 执行失败: Error: No such object: hn-chat
```

### A.5 git

```bash
git log -1 --format="%h %ad %s" --date=short v0.0.5        # cc8b454 2026-10-19 fix: 两轮全量缺陷修复...
git log --pretty="%h|%ad|%s" --date=short | grep -c "|fix"  # 22
```

## 附录 B：文档漂移清单（R8 验收对象）

| 位置 | 漂移内容 | 真实情况 |
|---|---|---|
| README.md:110 | "execute `das-start start deploy_chat.yaml`" | `deploy_service.py:458` 起注释明确弃用 das-start，改直接 `docker run`（commit `6fbfa2d`） |
| README.md Quick Start | 后端 "runs on `http://localhost:8000`" | 实际 systemd 单元监听 8100，nginx 反代 `/api/`、`/ws/` |
| README.md Features/Roadmap | 未提 code-audit 监控页 | `/api/code-audit/monitor` 是流量第一端点（65%） |
| CHANGELOG.md | 停在 v0.0.1 | tag 已至 v0.0.5（09-16 → 10-19 共 5 个版本周期） |
| README.md Roadmap "Phase 2" | 见附录 C | 多项与代码不符 |
| docs/AGENT.md | 与代码基本一致（现行） | 保持 |

## 附录 C：README "Phase 2" 路线图对照（2026-10-19 grep 结果）

| 路线图项 | 代码证据 | 状态 |
|---|---|---|
| WebSocket 实时部署日志 | `grep -rn "websocket" backend/` 0 命中；SSE 仅 agent（`agent_routes.py:200`、`app.py:1323`） | 未实现（SSE 已覆盖对话流，见非目标 4） |
| Consul 健康监控 | `backend/services/consul_service.py` 存在，`deployments` 表有 consul_* 字段 | 部分实现（注册链路） |
| 自动端口分配 | `deploy_service.py` 仅有冲突检查（:281） | 未实现，无使用痛点证据 → 不进本期 |
| 失败自动重启 | grep `restart_policy/auto_restart` 0 命中 | 未实现 → 非目标 3 |
| PostgreSQL | 仍 SQLite | 未实现 → 非目标 2 |
| 用户认证/权限 | `docs/AGENT.md` 明示内网无鉴权 | 未实现 → 非目标 1 |
| 镜像预热 / 多仓库 | grep 0 命中 | 未实现 → 非目标 3 |

## 附录 D：56 条用户消息主题编码（人工，允许少量重叠）

| 主题 | 条数(约) | 占比 | 代表消息（id） |
|---|---|---|---|
| 资源/清单查询（空闲卡、已部署、ip+端口、按机型号） | 15 | 27% | 「哪台服务器还有空闲显卡」×7 (23,67,79,80,90,115,117)；「给出ip和端口」×4 (73,92,113,96) |
| 第三方接入/连接信息 | 7 | 12.5% | 100,102,104,106,108,110,111 |
| 部署/下线/清理操作 | 16 | 29% | 25,29,31,33,43,47,63,65,27,39,41,69,71,78 |
| 部署卡死/超时投诉 | 5 | 9% | 49,51,54,55,59 |
| 调用情况观测 | 4 | 7% | 75,77,86,88 |
| 含明文密码 | 1 | 2% | 98 |
| 闲聊/确认/元问题 | 8 | 14% | 13,15,17,19,21,52,57,61 |

（底稿：`sqlite3 backend/deploy_platform.db "SELECT id,content FROM agent_messages WHERE role='user' ORDER BY id"`，共 56 条，2026-09-22 至 2026-10-16。）

## 附录 E：文档↔代码一致性检查表

| PRD 论断 | 检查命令 | 结果 |
|---|---|---|
| 部署已改 docker run，README 漂移 | `grep -n "das-start" README.md backend/services/deploy_service.py` | README.md:110 残留；deploy_service.py:458/827 为弃用说明 ✅ |
| api_key 字段存在且大量为空 | A.1 命令 | 14 empty / 6 set ✅ |
| servers 表无健康时间戳 | `sqlite3 backend/deploy_platform.db ".schema servers"` | 无 last_seen 类字段 ✅ |
| code-audit 端点无文档 | `grep -rn "code-audit" README.md docs/ | grep -v PRD-v0.0.6` | 0 命中（排除本 PRD 自身后复跑确认） ✅ |
| 监控配置含未注册 IP | 对比 `servers.ip` 与 JSON 内 IP | JSON 有 10.20.152.50（未注册）；缺 .134/.118/.90 ✅ |
| SSE 已存在且稳定 | `grep -rn "text/event-stream" backend/` + nginx 0 错误 | agent_routes.py:200、app.py:1323 ✅ |
| get_logs 工具被真实使用 | `sqlite3 ... "SELECT tool_name, COUNT(*) FROM agent_audit_logs WHERE event='tool.started'"` | get_logs 16 次 ✅ |
| 测试基线 316 项 | v0.0.5 提交说明 + `ls backend/tests/test_*.py | wc -l` = 28 个文件 | 以提交说明为准 ✅ |
