import unittest

from services.agent.codex_runtime import (
    CodexEvent,
    CodexRuntimeError,
    FakeCodexRuntime,
    IsolatedCodexSettings,
    OpenAICompatibleRuntime,
)


class FakeCodexRuntimeTest(unittest.TestCase):
    def test_isolated_settings_are_restrictive(self):
        settings = IsolatedCodexSettings.from_env(
            {
                "CODEX_API_KEY": "sk-test",
                "LIUGUANG_CODEX_MODEL": "gpt-5.4",
                "LIUGUANG_CODEX_PROVIDER": "codex_sdk",
            }
        )
        self.assertEqual(settings.sandbox, "read-only")
        self.assertEqual(settings.approval_mode, "never")
        self.assertFalse(settings.web_search)
        self.assertTrue(settings.workspace_dir.endswith("codex-empty"))
        self.assertEqual(settings.api_key, "sk-test")
        self.assertEqual(settings.model, "gpt-5.4")
        self.assertEqual(settings.provider, "codex_sdk")

    def test_openai_compatible_settings_use_dsv4f_base_url(self):
        settings = IsolatedCodexSettings.from_env(
            {
                "LIUGUANG_CODEX_BASE_URL": "http://10.20.152.50:34005/v1",
                "LIUGUANG_CODEX_MODEL": "dsv4f",
                "LIUGUANG_CODEX_API_KEY": "local-key",
            }
        )
        self.assertEqual(settings.provider, "openai_compatible")
        self.assertEqual(settings.base_url, "http://10.20.152.50:34005/v1")
        self.assertEqual(settings.model, "dsv4f")
        self.assertEqual(settings.api_key, "local-key")

    def test_settings_require_base_url_or_sdk_key(self):
        with self.assertRaises(CodexRuntimeError):
            IsolatedCodexSettings.from_env({})
        with self.assertRaises(CodexRuntimeError):
            IsolatedCodexSettings.from_env({"LIUGUANG_CODEX_PROVIDER": "codex_sdk"})

    def test_fake_runtime_replays_scripted_events(self):
        runtime = FakeCodexRuntime(
            [
                CodexEvent(type="message.delta", text="查询服务器"),
                CodexEvent(type="tool.call", tool_name="list_servers", tool_args={}),
                CodexEvent(type="message.completed", text="当前有 1 台服务器"),
            ]
        )

        async def _run():
            thread_id = await runtime.ensure_thread("c1")
            events = []
            async for event in runtime.run_turn(thread_id, "有哪些服务器？", page_context={"route": "/servers"}):
                events.append(event)
            return thread_id, events

        import asyncio

        thread_id, events = asyncio.run(_run())
        self.assertTrue(thread_id)
        self.assertEqual([event.type for event in events], ["message.delta", "tool.call", "message.completed"])
        self.assertEqual(events[1].tool_name, "list_servers")

    def test_openai_compatible_runtime_emits_tool_then_answer(self):
        settings = IsolatedCodexSettings.from_env(
            {
                "LIUGUANG_CODEX_BASE_URL": "http://10.20.152.50:34005/v1",
                "LIUGUANG_CODEX_MODEL": "dsv4f",
            }
        )
        replies = [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "list_servers", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "当前有 1 台服务器",
                        }
                    }
                ]
            },
        ]

        async def chat_fn(_payload):
            return replies.pop(0)

        calls = []

        async def execute_tool(name, arguments):
            calls.append((name, arguments))
            return [{"id": 1, "name": "gpu-a"}]

        runtime = OpenAICompatibleRuntime(settings, chat_fn=chat_fn)

        async def _run():
            thread_id = await runtime.ensure_thread("c2")
            events = []
            async for event in runtime.run_turn(
                thread_id,
                "有哪些服务器？",
                execute_tool=execute_tool,
            ):
                events.append(event)
            return events

        import asyncio

        events = asyncio.run(_run())
        self.assertEqual(calls, [("list_servers", {})])
        self.assertEqual(
            [event.type for event in events],
            ["tool.started", "tool.completed", "message.completed"],
        )
        self.assertEqual(events[-1].text, "当前有 1 台服务器")

    def test_openai_compatible_runtime_stamps_tool_results_with_timestamp(self):
        """工具结果进 history 必须带时间戳前缀：让模型能看到数据时效。"""
        settings = IsolatedCodexSettings.from_env(
            {
                "LIUGUANG_CODEX_BASE_URL": "http://10.20.152.50:34005/v1",
                "LIUGUANG_CODEX_MODEL": "dsv4f",
            }
        )
        replies = [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "get_gpu_status", "arguments": '{"server_id": 10}'},
                                }
                            ],
                        }
                    }
                ]
            },
            {"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        ]

        async def chat_fn(payload):
            # 第二次调用（拿到工具结果后）能看到带时间戳的 tool 消息
            tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
            if tool_msgs:
                self.assertTrue(tool_msgs[0]["content"].startswith("[查询于 "))
            return replies.pop(0)

        async def execute_tool(name, arguments):
            return [{"gpu": 0, "used": 80000, "free": False}]

        runtime = OpenAICompatibleRuntime(settings, chat_fn=chat_fn)

        async def _run():
            thread_id = await runtime.ensure_thread("c3")
            async for _ in runtime.run_turn(
                thread_id,
                ".134 有多少卡空闲？",
                execute_tool=execute_tool,
            ):
                pass

        import asyncio

        asyncio.run(_run())
        # history 里 tool 消息带时间戳
        history = runtime._histories[f"oaicompat-c3"]
        tool_msgs = [m for m in history if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertRegex(tool_msgs[0]["content"], r"^\[查询于 \d{4}-\d{2}-\d{2} \d{2}:\d{2}\] ")


if __name__ == "__main__":
    unittest.main()
