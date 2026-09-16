import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.agent_routes import create_agent_router, get_db
from database.models import Base, Model, Server
from services.agent.action_executor import ActionExecutor
from services.agent.codex_runtime import CodexEvent, FakeCodexRuntime
from services.agent.orchestrator import AgentOrchestrator


def _engine():
    return create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


class AgentApiTest(unittest.TestCase):
    def setUp(self):
        engine = _engine()
        Base.metadata.create_all(engine)
        self.Session = sessionmaker(bind=engine)
        self.db = self.Session()
        server = Server(name="gpu-a", ip="10.0.0.4", ssh_user="root", gpu_count=2)
        model = Model(name="qwen", path="/m", gpu_required=1)
        self.db.add_all([server, model])
        self.db.commit()
        self.db.refresh(server)
        self.db.refresh(model)
        self.server = server
        self.model = model

        runtime = FakeCodexRuntime(
            [
                CodexEvent(
                    type="tool.call",
                    tool_name="prepare_deployment",
                    tool_args={
                        "service_name": "qwen-chat",
                        "server_id": server.id,
                        "model_id": model.id,
                        "image": "vllm:latest",
                        "port": 34001,
                        "gpus": "0",
                    },
                ),
                CodexEvent(type="message.completed", text="请确认部署"),
            ]
        )
        app = FastAPI()
        app.state.orchestrator = AgentOrchestrator(runtime=runtime)
        app.state.executor = ActionExecutor(
            deploy_fn=lambda db, params: {"id": 101, "status": "pending"},
            undeploy_fn=lambda db, params: {"status": "deleted", "warnings": ["risk"], "message": "删除请求已执行"},
        )
        app.state.run_inline = True
        app.state.session_factory = self.Session
        app.state.sse_idle_timeout = 1.0
        app.include_router(create_agent_router())

        def override_db():
            session = self.Session()
            try:
                yield session
            finally:
                session.close()

        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app)

    def tearDown(self):
        self.db.close()

    def test_conversation_message_confirm_and_event_resume(self):
        created = self.client.post("/api/agent/conversations", json={"title": "部署"}).json()
        cid = created["id"]
        send = self.client.post(
            f"/api/agent/conversations/{cid}/messages",
            json={"content": "帮我部署 qwen", "page_context": {"route": "/deploy"}},
        )
        self.assertEqual(send.status_code, 200)

        events = self.client.get(f"/api/agent/conversations/{cid}/events").json()
        types = [item["event_type"] for item in events]
        self.assertIn("action.proposed", types)
        self.assertIn("turn.completed", types)
        proposed = next(item for item in events if item["event_type"] == "action.proposed")
        action_id = proposed["payload"]["id"]
        token = proposed["payload"]["confirm_token"]

        first = self.client.post(
            f"/api/agent/actions/{action_id}/confirm",
            json={"confirm_token": token, "idempotency_key": "ui-1"},
        )
        second = self.client.post(
            f"/api/agent/actions/{action_id}/confirm",
            json={"confirm_token": token, "idempotency_key": "ui-1"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["deployment_id"], 101)
        self.assertEqual(second.json()["id"], first.json()["id"])

        last_id = events[0]["id"]
        resumed = self.client.get(f"/api/agent/conversations/{cid}/events", params={"after_id": last_id}).json()
        self.assertTrue(all(item["id"] > last_id for item in resumed))

    def test_sse_replays_completed_turn(self):
        created = self.client.post("/api/agent/conversations", json={"title": "sse"}).json()
        cid = created["id"]
        self.client.post(f"/api/agent/conversations/{cid}/messages", json={"content": "部署"})
        chunks: list[str] = []
        with self.client.stream("GET", f"/api/agent/conversations/{cid}/stream") as response:
            self.assertEqual(response.status_code, 200)
            for chunk in response.iter_bytes():
                text = chunk.decode("utf-8")
                chunks.append(text)
                if "turn.completed" in "".join(chunks):
                    break
        body = "".join(chunks)
        self.assertIn("turn.completed", body)


if __name__ == "__main__":
    unittest.main()
