import asyncio
import json
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.agent import list_events, list_messages
from database.models import Base, Model, Server
from services.agent.codex_runtime import CodexEvent, FakeCodexRuntime
from services.agent.orchestrator import AgentOrchestrator


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class AgentOrchestratorTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        server = Server(name="gpu-a", ip="10.0.0.3", ssh_user="root", gpu_count=2)
        model = Model(name="qwen", path="/m", gpu_required=1)
        self.db.add_all([server, model])
        self.db.commit()
        self.db.refresh(server)
        self.db.refresh(model)
        self.server = server
        self.model = model

    def tearDown(self):
        self.db.close()

    def test_missing_params_are_asked_without_proposing(self):
        runtime = FakeCodexRuntime(
            [
                CodexEvent(type="message.completed", text="还缺少 GPU 和端口，请补充。"),
            ]
        )
        orch = AgentOrchestrator(runtime=runtime)
        conversation = asyncio.run(orch.create_conversation(self.db, title="test"))
        asyncio.run(orch.handle_user_message(self.db, conversation.id, "帮我部署 qwen"))
        events = list_events(self.db, conversation.id)
        types = [event.event_type for event in events]
        self.assertIn("turn.completed", types)
        self.assertNotIn("action.proposed", types)

    def test_query_tool_and_deploy_proposal_are_streamed(self):
        runtime = FakeCodexRuntime(
            [
                CodexEvent(type="message.delta", text="先查资源"),
                CodexEvent(type="tool.call", tool_name="list_servers", tool_args={}),
                CodexEvent(
                    type="tool.call",
                    tool_name="prepare_deployment",
                    tool_args={
                        "service_name": "qwen-chat",
                        "server_id": self.server.id,
                        "model_id": self.model.id,
                        "image": "vllm:latest",
                        "port": 34001,
                        "gpus": "0",
                    },
                ),
                CodexEvent(type="message.completed", text="请确认部署参数"),
            ]
        )
        orch = AgentOrchestrator(runtime=runtime)
        conversation = asyncio.run(orch.create_conversation(self.db))
        asyncio.run(
            orch.handle_user_message(
                self.db,
                conversation.id,
                "部署 qwen",
                page_context={"route": "/deploy", "selected_ids": {"server_id": self.server.id}},
            )
        )
        events = list_events(self.db, conversation.id)
        types = [event.event_type for event in events]
        self.assertIn("message.delta", types)
        self.assertIn("tool.started", types)
        self.assertIn("tool.completed", types)
        self.assertIn("action.proposed", types)
        self.assertIn("turn.completed", types)
        proposed = [json.loads(event.payload) for event in events if event.event_type == "action.proposed"]
        self.assertEqual(proposed[0]["action_type"], "deploy")
        self.assertTrue(proposed[0]["confirm_token"])

    def test_rejects_unknown_tool_from_model(self):
        runtime = FakeCodexRuntime(
            [CodexEvent(type="tool.call", tool_name="exec_command", tool_args={"cmd": "rm -rf /"})]
        )
        orch = AgentOrchestrator(runtime=runtime)
        conversation = asyncio.run(orch.create_conversation(self.db))
        asyncio.run(orch.handle_user_message(self.db, conversation.id, "删掉所有服务"))
        events = list_events(self.db, conversation.id)
        types = [event.event_type for event in events]
        self.assertIn("turn.failed", types)
        payloads = [json.loads(event.payload) for event in events if event.event_type == "turn.failed"]
        self.assertIn("not allowed", payloads[0]["error"])

    def test_page_context_is_sanitized_before_prompt(self):
        runtime = FakeCodexRuntime([CodexEvent(type="message.completed", text="ok")])
        orch = AgentOrchestrator(runtime=runtime)
        conversation = asyncio.run(orch.create_conversation(self.db))
        asyncio.run(
            orch.handle_user_message(
                self.db,
                conversation.id,
                "当前页帮我看看",
                page_context={
                    "route": "/servers",
                    "selected_ids": {"server_id": 1},
                    "ssh_password": "nope",
                    "form_draft": {"api_key": "sk"},
                },
            )
        )
        self.assertTrue(runtime.prompts)
        self.assertNotIn("nope", runtime.prompts[0])
        self.assertNotIn("sk", runtime.prompts[0])
        self.assertIn("/servers", runtime.prompts[0])


if __name__ == "__main__":
    unittest.main()
