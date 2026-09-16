import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, ImageVersion, Model, Server
from services.agent.tools.registry import ToolError, get_tool_names, invoke_tool


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class AgentToolsTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(
            name="gpu-a",
            ip="10.0.0.1",
            ssh_user="root",
            ssh_password="hidden",
            ssh_key="PRIVATE",
            status="online",
            gpu_count=8,
        )
        self.model = Model(name="qwen", path="/models/qwen", gpu_required=2, size="14B")
        self.image = ImageVersion(name="vllm", version="0.8", image_url="vllm:latest", is_latest=1)
        self.db.add_all([self.server, self.model, self.image])
        self.db.commit()
        self.db.refresh(self.server)
        self.db.refresh(self.model)
        self.db.refresh(self.image)
        self.deploy = Deployment(
            service_name="qwen-chat",
            server_id=self.server.id,
            model_id=self.model.id,
            image="vllm:latest",
            port=34001,
            gpus="0,1",
            status="running",
            api_key="sk-deploy",
        )
        self.db.add(self.deploy)
        self.db.commit()
        self.db.refresh(self.deploy)

    def tearDown(self):
        self.db.close()

    def test_tool_whitelist_does_not_include_shell(self):
        names = get_tool_names()
        self.assertIn("list_servers", names)
        self.assertIn("prepare_deployment", names)
        self.assertIn("prepare_undeploy", names)
        self.assertNotIn("exec_command", names)
        self.assertNotIn("ssh", names)

    def test_unknown_tool_is_rejected(self):
        with self.assertRaises(ToolError):
            invoke_tool(self.db, "rm", {})

    def test_list_servers_redacts_secrets(self):
        result = invoke_tool(self.db, "list_servers", {})
        self.assertEqual(result[0]["name"], "gpu-a")
        self.assertNotIn("ssh_password", result[0])
        self.assertNotIn("ssh_key", result[0])

    def test_list_deployments_redacts_api_key(self):
        result = invoke_tool(self.db, "list_deployments", {})
        self.assertEqual(result[0]["service_name"], "qwen-chat")
        self.assertEqual(result[0]["api_key"], "[REDACTED]")

    def test_prepare_deployment_requires_ids(self):
        with self.assertRaises(ToolError):
            invoke_tool(self.db, "prepare_deployment", {"service_name": "x"})

    def test_prepare_deployment_returns_proposal_params(self):
        result = invoke_tool(
            self.db,
            "prepare_deployment",
            {
                "service_name": "qwen-new",
                "server_id": self.server.id,
                "model_id": self.model.id,
                "image": "vllm:latest",
                "port": 34002,
                "gpus": "2,3",
            },
        )
        self.assertEqual(result["action_type"], "deploy")
        self.assertEqual(result["params"]["server_id"], self.server.id)
        self.assertEqual(result["params"]["model_id"], self.model.id)

    def test_prepare_undeploy_includes_risk_warning(self):
        result = invoke_tool(self.db, "prepare_undeploy", {"deployment_id": self.deploy.id})
        self.assertEqual(result["action_type"], "undeploy")
        self.assertIn("docker rm -f", result["warnings"][0])

    def test_prepare_create_server_returns_proposal(self):
        result = invoke_tool(
            self.db,
            "prepare_create_server",
            {"name": "gpu-b", "ip": "10.0.0.2", "ssh_user": "root", "gpu_count": 4},
        )
        self.assertEqual(result["action_type"], "create_server")
        self.assertEqual(result["params"]["ip"], "10.0.0.2")

    def test_prepare_delete_server_warns_when_deployments_exist(self):
        result = invoke_tool(self.db, "prepare_delete_server", {"server_id": self.server.id})
        self.assertEqual(result["action_type"], "delete_server")
        self.assertTrue(any("部署记录" in warning for warning in result["warnings"]))

    def test_prepare_create_model_only_requires_name(self):
        # 多机路径时代：path/gpu_required 不再必填，不应触发追问
        result = invoke_tool(
            self.db,
            "prepare_create_model",
            {"name": "Qwen3.6-35B-A3B"},
        )
        self.assertEqual(result["action_type"], "create_model")
        self.assertEqual(result["params"]["name"], "Qwen3.6-35B-A3B")
        self.assertIsNone(result["params"]["path"])
        self.assertEqual(result["params"]["gpu_required"], 1)

    def test_prepare_create_model_accepts_vram_fields(self):
        result = invoke_tool(
            self.db,
            "prepare_create_model",
            {
                "name": "Qwen3.6-35B-A3B",
                "weight_bytes": 70_000_000_000,
                "vram_overhead_gb": 15,
            },
        )
        self.assertEqual(result["params"]["weight_bytes"], 70_000_000_000)
        self.assertEqual(result["params"]["vram_overhead_gb"], 15)

    def test_get_template_and_validate(self):
        templates = invoke_tool(self.db, "list_templates", {})
        if not templates:
            self.skipTest("no templates loaded")
        name = templates[0]["name"]
        detail = invoke_tool(self.db, "get_template", {"template_name": name})
        self.assertEqual(detail["name"], name)
        validation = invoke_tool(self.db, "validate_template", {"template_name": name, "params": {}})
        self.assertIn("valid", validation)


if __name__ == "__main__":
    unittest.main()
