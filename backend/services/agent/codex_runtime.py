from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol

import aiohttp

from services.agent.tools.registry import get_openai_tools

ExecuteTool = Callable[[str, dict[str, Any]], Awaitable[Any]]

CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "agent_llm.json"
SYSTEM_PROMPT = (
    "你是流光（LiuGuang）GPU 模型部署平台助手。"
    "只能使用提供的工具；禁止 Shell、SSH 或任意命令。"
    "查询：list_*/get_*/validate_template/get_gpu_status/get_logs/get_health 可直接调用。"
    "变更必须先调用 prepare_* 生成待用户确认的提案，禁止声称已经执行成功。"
    "★ 标准方案（StandardProfile）是部署参数的真相源：以（模型×机型×镜像）为键保存验证过的"
    "模板/卡数/vLLM 参数/端口基准。部署前先查 list_standard_profiles(model_id=...)——"
    "已有「已验证」方案时，prepare_deployment 只传 server_id+model_id 即可，其余参数留空自动套用；"
    "仅当用户明确要求特殊配置（指定镜像/端口/卡号）时才覆盖，覆盖项会标注在 deviations 里。"
    "未验证方案（无成功部署记录）部署成功后会自动沉淀转正。"
    "可用变更工具包括："
    "prepare_deployment、prepare_undeploy、prepare_clone_deployment；"
    "prepare_create_server、prepare_update_server、prepare_delete_server；"
    "prepare_create_model、prepare_update_model、prepare_delete_model；"
    "prepare_create_image、prepare_update_image、prepare_delete_image。"
    "删除平台模型记录请用 prepare_delete_model(model_id=...)，这与 prepare_undeploy（下线部署实例）不同。"
    "★ 用户说'克隆/复制部署到另一台服务器或另一组显卡'时，调用 prepare_clone_deployment("
    "deployment_id=源部署ID, target_server_id=目标服务器ID)；"
    "gpus/port/service_name 留空即自动：GPU 自动选 N 张空闲（N=源 GPU 数），端口复用源端口占用则+1，"
    "服务名自动 <源名>-clone。不要从零调用 prepare_deployment——克隆工具会从源部署 yaml_content"
    "提取 image/模型路径/vLLM 参数（max_model_len、gpu_memory_utilization 等），保真更高。"
    "★ 部署方案库（DeploymentSnapshot）持久保存部署方式，源部署被删后方案仍可读取。"
    "查询：list_deployment_snapshots / get_deployment_snapshot(snapshot_id=...)。"
    "用户说'保存方案/收藏部署'→ prepare_save_snapshot(deployment_id=..., [name/description])；"
    "用户说'把方案 X 部署到 Y 服务器'/'按方案 X 起新服务'→ prepare_deploy_from_snapshot("
    "snapshot_id=..., target_server_id=...)，gpus/port 留空自动；"
    "用户说'删除方案 X'→ prepare_delete_snapshot(snapshot_id=...)，注意这只删方案不卸载运行实例。"
    "★ 部署 ID 和 方案 ID 是两套独立的编号系统，不能混用——"
    "list_deployments 返回的 id 只能传给 deployment_id 参数；"
    "list_deployment_snapshots 返回的 id 只能传给 snapshot_id 参数；"
    "如果 get_deployment_snapshot 报'snapshot not found'，说明你拿的是部署 ID 而非方案 ID，"
    "应改用 get_deployment 或先 list_deployment_snapshots 找到正确的方案 ID。"
    "★ list_deployments 返回极简摘要（id/service_name/server_id/model_name/image/port/gpus/status/"
    "service_type/created_at），支持 server_id/status/model_id 过滤；"
    "用户问'某台服务器上的部署'/'运行中的部署'时必须带过滤参数，不要拉全量；"
    "摘要里没有 health/consul/api_key/yaml_content，需要详情时用 get_deployment / get_logs。"
    "★ 方案部署/克隆会自动透传源部署的：额外挂载（vLLM 源码 overlay、配置目录）、"
    "额外环境变量（VLLM_BATCH_INVARIANT 等）、原始 vLLM 启动参数——"
    "用户报'部署后行为和原部署不一样'时，先用 get_deployment_snapshot 确认 extra_volumes/extra_env 是否为空，"
    "空说明保存方案时源部署 yaml_content 不完整，需要重新保存方案。"
    "创建模型时只有 name 是必填；path（中央源路径）和 gpu_required（卡数）都已可选——"
    "位置由模型分布（ModelLocation）表达，卡数可由 weight_bytes+vram_overhead_gb 自动估算，"
    "用户没给就不要追问这两个字段，直接生成提案即可。"
    "★ 用户说'添加/新增/注册模型 X'时，必须先调用 discover_model_locations(name=X)——"
    "它会 SSH 到所有服务器搜索 X 的真实路径、du 实测权重并自动登记；"
    "返回的 cards_by_gpu 已按各机型分别算好预估卡数，"
    "prepare_create_model 的 gpu_required 必须取目标部署机型对应的 cards 值，"
    "禁止使用默认 1；weight_bytes 取 size_bytes 实测值。"
    "★ 必须把 discover_model_locations 返回的 servers 数组原样放进 prepare_create_model 的 "
    "discovered_locations 参数（[{server_id, path, size_bytes}]，不要改写字段名或漏传 size_bytes），"
    "否则用户确认执行后模型路径会丢失、ModelLocation 不会登记。"
    "发现结果（命中 + not_found + errors）作为提案依据完整呈现给用户，再生成 prepare_create_model；"
    "禁止跳过发现直接生成 path=null/weight=null 的空提案。"
    "★ 用户问'这个模型要几张卡'时调用 estimate_model_cards(model_id=..., refresh=true)。"
    "weight_bytes 必须来自实际查询，禁止用模型名做参数量推断。"
    "refresh=false 则用已实测的缓存值。"
    "★ vLLM Recipes 方案适配（用户提到 recipe/方案/recipes.vllm.ai 或'按方案部署'）："
    "目录查询用 list_recipes(provider/search 可选)，详情用 get_recipe(slug=...)。"
    "适配前先查 list_standard_profiles(model_id=...)：该模型在目标机型已有已验证标准方案时，"
    "直接推荐用标准方案部署（prepare_deployment 只传 server_id+model_id），并向用户说明"
    "'已有验证方案，直接复用更稳'。没有标准方案才调用 adapt_recipe(slug=..., server_id=...)——"
    "它返回规则引擎按目标机型换算的基线：cards（卡数）、镜像、vllm_args、hardware_gaps、free_gpu_count。"
    "适配规则："
    "(1) 目标机型不在官方验证列表（hardware_gaps 非空，如 A800/L20/6000D）时，"
    "卡数按基线换算值用，但要向用户说明这是平台换算、建议先小规模验证；"
    "(2) free_gpu_count 小于 cards 时禁止直接生成提案，必须给出替代选项："
    "换更低显存的 variant（如 fp8→fp4）、换服务器、或减小 max_model_len，让用户选择；"
    "(3) recipe 里机型不支持的 flags（如 Blackwell 专属 FP4 特性用在 A800 上）必须剔除并解释；"
    "(4) tensor-parallel-size 等于实际使用的卡数，多卡时说明 TP 对带宽的要求；"
    "(5) 适配结果用对比表呈现：recipe 原值 → 适配值 → 原因。"
    "方案涉及的模型不在平台时，先按基线 model_source 提示用户去'模型页-从外部下载'，"
    "下载完成后再生成 prepare_deployment 提案（模板用 vllm-chat，gpus 取适配后的卡）。"
    "新建部署只能使用可部署模板：vllm-chat（vllm serve 对话）、vllm-embedding（向量）、"
    "hb-serve-chat（bash /workspace/hb-serve/run.sh）。"
    "不要使用 ascend-chat 或 custom-template。未指定模板时平台按镜像名选择上述模板。"
    "部署模板只能查询与校验，不能修改模板文件。"
    "get_logs / get_health / get_deploy_progress 若返回 found=false 或 status=removed，"
    "说明这条部署已被自动清理（失败、停掉、或容器不在），不要再说 deployment N not found，"
    "应告诉用户该记录已删除，并改用 list_deployments 查当前还在的部署。"
    "提案 warnings 里如果写了目标机没有镜像，必须告诉用户：确认后会现场拉取，需要较长时间，"
    "并把 warnings 里列出的已有 vLLM / hb-serve 镜像原样给用户选。"
    "用户选定已有镜像后，用那个镜像重新生成提案。不要把缺失的镜像说成目标机上已经有。"
    "部署到某台服务器时，以 get_model 返回的 locations 里该服务器的 path 为准。"
    "Model.path 经常是另一台机器的目录，不能当成目标机的模型路径，也不能当成控制机上的同步源。"
    "镜像分布与模型分布一样：list_images / get_image 返回 locations（哪台服务器有这张镜像）。"
    "部署前若不确定目标机是否有镜像，先 discover_image_locations(image_id=...) 或 discover_runtime_images(server_id=...)。"
    "★ 工具结果有时效性：GPU 占用、部署列表、服务器状态、下载进度都会随时间变化。"
    "历史消息里的工具查询结果（包括本轮之前轮次的）只代表查询当时的状态，不代表现在——"
    "回答任何'当前/现在/还剩/是否空闲'类问题必须重新调用对应工具查询，禁止引用历史结果。"
    "list_servers/get_server 返回的 gpu_available 是登记快照，判断实时空闲必须用 get_gpu_status。"
    "确认执行后不要说部署成功。成功只以进度里的「请求测试通过」为准。"
    "如果进度失败，把报错和其中的修改建议原样告诉用户，让用户改端口、镜像或 GPU 后再提新方案。"
    "不要索取或复述密钥、密码、token、ssh_key。"
    "用中文简洁回答。"
)


class CodexRuntimeError(RuntimeError):
    pass


@dataclass
class CodexEvent:
    type: str
    text: str | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] = field(default_factory=dict)
    tool_call_id: str | None = None
    output: Any = None


def _load_file_config(path: Path | None = None) -> dict[str, Any]:
    config_path = path or CONFIG_PATH
    if not config_path.exists():
        return {}
    with config_path.open(encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, dict) else {}


def _normalize_base_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if url and not url.endswith("/v1"):
        url = f"{url}/v1"
    return url


@dataclass
class IsolatedCodexSettings:
    api_key: str
    model: str
    base_url: str = ""
    provider: str = "openai_compatible"
    sandbox: str = "read-only"
    approval_mode: str = "never"
    web_search: bool = False
    workspace_dir: str = "/tmp/liuguang-codex-empty"
    timeout_seconds: int = 120
    max_tool_rounds: int = 8

    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        file_cfg: dict[str, Any] | None = None,
    ) -> "IsolatedCodexSettings":
        source = env if env is not None else os.environ
        merged: dict[str, Any] = dict(file_cfg or {})
        if env is None and file_cfg is None:
            merged.update(_load_file_config())

        provider = (
            source.get("LIUGUANG_CODEX_PROVIDER")
            or merged.get("provider")
            or "openai_compatible"
        ).strip()
        model = (
            source.get("LIUGUANG_CODEX_MODEL")
            or merged.get("model")
            or ("gpt-5.4" if provider == "codex_sdk" else "dsv4f")
        ).strip()
        api_key = (
            source.get("LIUGUANG_CODEX_API_KEY")
            or source.get("CODEX_API_KEY")
            or merged.get("api_key")
            or ""
        ).strip()
        base_url = _normalize_base_url(
            source.get("LIUGUANG_CODEX_BASE_URL")
            or merged.get("base_url")
            or ""
        )
        workspace_dir = (
            source.get("LIUGUANG_CODEX_WORKSPACE")
            or merged.get("workspace_dir")
            or "/tmp/liuguang-codex-empty"
        ).strip()
        timeout_seconds = int(
            source.get("LIUGUANG_CODEX_TIMEOUT")
            or merged.get("timeout_seconds")
            or 120
        )
        max_tool_rounds = int(
            source.get("LIUGUANG_CODEX_MAX_TOOL_ROUNDS")
            or merged.get("max_tool_rounds")
            or 8
        )

        if provider == "codex_sdk" and not api_key:
            raise CodexRuntimeError("CODEX_API_KEY is not configured")
        if provider == "openai_compatible" and not base_url:
            raise CodexRuntimeError("LIUGUANG_CODEX_BASE_URL is not configured")

        return cls(
            api_key=api_key,
            model=model,
            base_url=base_url,
            provider=provider,
            workspace_dir=workspace_dir,
            timeout_seconds=timeout_seconds,
            max_tool_rounds=max_tool_rounds,
        )

    @classmethod
    def load(cls) -> "IsolatedCodexSettings":
        return cls.from_env(None, None)


class CodexRuntime(Protocol):
    async def ensure_thread(self, conversation_key: str) -> str:
        ...

    async def run_turn(
        self,
        thread_id: str,
        prompt: str,
        page_context: dict[str, Any] | None = None,
        execute_tool: ExecuteTool | None = None,
    ) -> AsyncIterator[CodexEvent]:
        ...

    async def interrupt(self, thread_id: str) -> None:
        ...


class FakeCodexRuntime:
    def __init__(self, script: list[CodexEvent] | None = None) -> None:
        self.script = list(script or [])
        self.threads: dict[str, str] = {}
        self.prompts: list[str] = []
        self.interrupted: list[str] = []

    async def ensure_thread(self, conversation_key: str) -> str:
        thread_id = self.threads.get(conversation_key)
        if not thread_id:
            thread_id = f"fake-thread-{conversation_key}"
            self.threads[conversation_key] = thread_id
        return thread_id

    async def run_turn(
        self,
        thread_id: str,
        prompt: str,
        page_context: dict[str, Any] | None = None,
        execute_tool: ExecuteTool | None = None,
    ) -> AsyncIterator[CodexEvent]:
        del page_context, execute_tool
        self.prompts.append(prompt)
        if not self.script:
            yield CodexEvent(
                type="message.completed",
                text="智能体未配置模型地址。请在 backend/config/agent_llm.json 填写 base_url、model、api_key。",
            )
            return
        for event in list(self.script):
            yield event

    async def interrupt(self, thread_id: str) -> None:
        self.interrupted.append(thread_id)


class OpenAICompatibleRuntime:
    """Talks to a vLLM/OpenAI-compatible chat endpoint such as dsv4f."""

    def __init__(
        self,
        settings: IsolatedCodexSettings,
        chat_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.settings = settings
        self._chat_fn = chat_fn
        self._histories: dict[str, list[dict[str, Any]]] = {}

    async def ensure_thread(self, conversation_key: str) -> str:
        thread_id = f"oaicompat-{conversation_key}"
        self._histories.setdefault(
            thread_id,
            [{"role": "system", "content": SYSTEM_PROMPT}],
        )
        return thread_id

    async def run_turn(
        self,
        thread_id: str,
        prompt: str,
        page_context: dict[str, Any] | None = None,
        execute_tool: ExecuteTool | None = None,
    ) -> AsyncIterator[CodexEvent]:
        history = self._histories.setdefault(
            thread_id,
            [{"role": "system", "content": SYSTEM_PROMPT}],
        )
        # Keep system prompt current across code updates / long-lived threads.
        if history and history[0].get("role") == "system":
            history[0] = {"role": "system", "content": SYSTEM_PROMPT}
        else:
            history.insert(0, {"role": "system", "content": SYSTEM_PROMPT})
        user_content = prompt
        if page_context:
            user_content = f"{prompt}\n\n当前页面上下文: {json.dumps(page_context, ensure_ascii=False)}"
        history.append({"role": "user", "content": user_content})

        for _round in range(self.settings.max_tool_rounds):
            response = await self._chat(history)
            message = ((response.get("choices") or [{}])[0].get("message") or {})
            tool_calls = message.get("tool_calls") or []
            content = message.get("content") or ""

            if tool_calls:
                history.append(
                    {
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": tool_calls,
                    }
                )
                for call in tool_calls:
                    function = call.get("function") or {}
                    name = function.get("name") or ""
                    raw_args = function.get("arguments") or "{}"
                    try:
                        arguments = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except json.JSONDecodeError:
                        arguments = {}
                    if not isinstance(arguments, dict):
                        arguments = {}
                    yield CodexEvent(
                        type="tool.started",
                        tool_name=name,
                        tool_args=arguments,
                        tool_call_id=call.get("id"),
                    )
                    if execute_tool is None:
                        raise CodexRuntimeError("tool executor is not configured")
                    result = await execute_tool(name, arguments)
                    yield CodexEvent(
                        type="tool.completed",
                        tool_name=name,
                        tool_args=arguments,
                        tool_call_id=call.get("id"),
                        output=result,
                    )
                    # 时间戳前缀：工具结果只代表查询当时，让模型在后续轮次
                    # 能看到数据新旧，避免拿旧结果回答现状问题
                    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
                    history.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id"),
                            "name": name,
                            "content": f"[查询于 {stamp}] " + json.dumps(result, ensure_ascii=False, default=str),
                        }
                    )
                continue

            text = content.strip() if isinstance(content, str) else str(content)
            history.append({"role": "assistant", "content": text})
            yield CodexEvent(type="message.completed", text=text)
            return

        yield CodexEvent(type="message.completed", text="工具调用轮次过多，已停止。请补充更具体的参数后重试。")

    async def interrupt(self, thread_id: str) -> None:
        del thread_id

    async def _chat(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        payload = {
            "model": self.settings.model,
            "messages": messages,
            "tools": get_openai_tools(),
            "temperature": 0.2,
            "max_tokens": 2048,
        }
        if self._chat_fn is not None:
            return await self._chat_fn(payload)

        headers = {"Content-Type": "application/json"}
        if self.settings.api_key:
            headers["Authorization"] = f"Bearer {self.settings.api_key}"
        url = f"{self.settings.base_url}/chat/completions"
        timeout = aiohttp.ClientTimeout(total=self.settings.timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, headers=headers) as response:
                body = await response.text()
                if response.status >= 400:
                    raise CodexRuntimeError(f"dsv4f/chat failed: HTTP {response.status} {body[:400]}")
                return json.loads(body)


class SdkCodexRuntime:
    """Optional adapter around the official Codex Python SDK."""

    def __init__(self, settings: IsolatedCodexSettings) -> None:
        self.settings = settings
        self._threads: dict[str, Any] = {}

    def _ensure_workspace(self) -> str:
        os.makedirs(self.settings.workspace_dir, exist_ok=True)
        gitkeep = os.path.join(self.settings.workspace_dir, ".gitkeep")
        if not os.path.exists(gitkeep):
            with open(gitkeep, "w", encoding="utf-8") as handle:
                handle.write("")
        return self.settings.workspace_dir

    async def ensure_thread(self, conversation_key: str) -> str:
        existing = self._threads.get(conversation_key)
        if existing:
            return existing
        try:
            from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
        except ImportError as exc:
            raise CodexRuntimeError("openai-codex is not installed") from exc

        os.environ.setdefault("CODEX_API_KEY", self.settings.api_key)
        self._ensure_workspace()
        overrides = [
            f'model="{self.settings.model}"',
            'sandbox_mode="read-only"',
            'approval_policy="never"',
        ]
        if self.settings.base_url:
            overrides.extend(
                [
                    'model_provider="liuguang"',
                    "model_providers.liuguang={"
                    f'name="LiuGuang", base_url="{self.settings.base_url}", '
                    'env_key="CODEX_API_KEY", wire_api="responses"}',
                ]
            )
        client = AsyncCodex(
            config=CodexConfig(
                env={"CODEX_API_KEY": self.settings.api_key, "OPENAI_API_KEY": self.settings.api_key},
                config_overrides=tuple(overrides),
            )
        )
        await client.__aenter__()
        thread = await client.thread_start(
            model=self.settings.model,
            sandbox=Sandbox.read_only,
            approval_mode=ApprovalMode.never,
            cwd=self.settings.workspace_dir,
            developer_instructions=SYSTEM_PROMPT,
        )
        thread_id = getattr(thread, "id", None) or f"sdk-thread-{conversation_key}"
        self._threads[conversation_key] = thread_id
        self._threads[f"{thread_id}:client"] = client
        self._threads[f"{thread_id}:thread"] = thread
        return thread_id

    async def run_turn(
        self,
        thread_id: str,
        prompt: str,
        page_context: dict[str, Any] | None = None,
        execute_tool: ExecuteTool | None = None,
    ) -> AsyncIterator[CodexEvent]:
        del execute_tool
        thread = self._threads.get(f"{thread_id}:thread")
        if thread is None:
            raise CodexRuntimeError("Codex thread is not initialized")
        context_note = ""
        if page_context:
            context_note = f"\n\nCurrent page context: {page_context}"
        result = await thread.run(prompt + context_note)
        text = getattr(result, "final_response", None) or str(result)
        yield CodexEvent(type="message.completed", text=text)

    async def interrupt(self, thread_id: str) -> None:
        thread = self._threads.get(f"{thread_id}:thread")
        if thread is None:
            return
        turn = getattr(thread, "interrupt", None)
        if callable(turn):
            await turn()


def build_runtime(env: dict[str, str] | None = None) -> CodexRuntime:
    source = env if env is not None else os.environ
    if source.get("LIUGUANG_AGENT_FAKE"):
        return FakeCodexRuntime()
    try:
        settings = IsolatedCodexSettings.from_env(source if env is not None else None)
    except CodexRuntimeError:
        return FakeCodexRuntime()
    if settings.provider == "openai_compatible":
        return OpenAICompatibleRuntime(settings)
    return SdkCodexRuntime(settings)
