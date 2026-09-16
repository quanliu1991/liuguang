# 流光智能体

右侧智能体面板可以查询平台资源、准备部署/下线提案，并在用户确认后调用现有部署服务。

## 能力边界

- 自动执行（只读）：服务器/模型/镜像/模板列表与详情、模板参数校验、GPU、部署状态、日志预览、健康字段查询。
- 必须确认后执行：
  - 部署 / 下线
  - 服务器增删改（不含 SSH 密钥/密码，密钥请在页面配置）
  - 模型增删改（只有 `name` 必填；`path` 与 `gpu_required` 可选，多机路径用模型分布（ModelLocation）表达，卡数可由 `weight_bytes + vram_overhead_gb` 自动估算）
  - 镜像版本增删改
- 部署模板来自 `template_registry` 文件，智能体只能查询与校验，不能修改模板文件本身。
- 智能体没有通用 Shell、SSH、数据库或任意 HTTP 权限。
- 平台仍为内网无鉴权。二次确认只能防止误操作，不能证明真实操作者。

## 下线语义

下线沿用现有实现：`docker rm -f <service_name>`，随后删除数据库记录。远端删除失败时仍可能删除记录，且不会注销 Consul，也不会停止 K8s/containerd 工作负载。界面和接口必须提示：**删除请求已执行，不代表实例已确认释放资源。**

## 安装 Codex

在后端虚拟环境中安装官方 SDK（`requirements.txt` 已包含）：

```bash
cd backend
pip install -r requirements.txt
```

当前对话默认不走 OpenAI 官方 Codex Responses 接口，而是把 Codex 运行时接到你们自己部署的 **dsv4f**（OpenAI 兼容 Chat Completions）。官方 `openai-codex` 仍会安装，便于以后切回 Codex SDK。

## 配置 base_url / API Key / 模型

编辑 [backend/config/agent_llm.json](backend/config/agent_llm.json)：

```json
{
  "provider": "openai_compatible",
  "base_url": "http://10.20.152.50:34005/v1",
  "model": "dsv4f",
  "api_key": "",
  "timeout_seconds": 120,
  "max_tool_rounds": 8
}
```

当前探测可用的 dsv4f 地址是 `http://10.20.152.50:34005/v1`，不配 API Key 也能调用 `/v1/chat/completions`。若服务开启了鉴权，把 `api_key` 填上，或用环境变量覆盖（不要把真实密钥提交进 git）：

```bash
export LIUGUANG_CODEX_BASE_URL=http://10.20.152.50:34005/v1
export LIUGUANG_CODEX_MODEL=dsv4f
export LIUGUANG_CODEX_API_KEY=你的密钥    # 可选，等价于 CODEX_API_KEY
```

本地覆盖文件 `backend/config/agent_llm.local.json` 已被 gitignore。

切换官方 Codex SDK（需要 OpenAI Codex 账号/密钥，且接口需兼容 Responses API）：

```bash
export LIUGUANG_CODEX_PROVIDER=codex_sdk
export CODEX_API_KEY=...
```

强制假运行时：

```bash
export LIUGUANG_AGENT_FAKE=1
```

改完配置后重启 uvicorn。打开任意页面右上角机器人图标即可对话。

## 扩展新的人工操作

1. 在 `backend/services/agent/tools/registry.py` 注册白名单工具。
2. 只读工具直接执行；变更工具只能 `prepare_*` 并生成确认提案。
3. 在 `ActionExecutor` 增加确定性执行路径，复用现有 service，不要让 Codex 拼接命令。
4. 补单元测试：白名单拒绝、参数校验、脱敏、确认令牌、幂等执行。
