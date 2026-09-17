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

    def test_list_deployments_strips_yaml_content(self):
        """yaml_content 不应进入智能体上下文（几百 KB 噪声）。"""
        self.deploy.yaml_content = "name: qwen-chat\nimage: vllm:latest\n" * 100
        self.db.commit()
        result = invoke_tool(self.db, "list_deployments", {})
        self.assertEqual(len(result), 1)
        self.assertNotIn("yaml_content", result[0])
        self.assertIn("service_name", result[0])
        self.assertIn("status", result[0])

    def test_list_deployments_filters_by_server_status_model(self):
        """server_id / status / model_id 过滤返回子集，不命中时为空列表。"""
        other_server = Server(name="gpu-b", ip="10.0.0.2", ssh_user="root", status="online", gpu_count=8)
        self.db.add(other_server)
        self.db.commit()
        self.db.refresh(other_server)
        self.db.add(Deployment(
            service_name="qwen-chat-b", server_id=other_server.id,
            model_id=self.model.id, image="vllm:latest", port=34002,
            gpus="0", status="stopped",
        ))
        self.db.commit()

        by_server = invoke_tool(self.db, "list_deployments", {"server_id": other_server.id})
        self.assertEqual(len(by_server), 1)
        self.assertEqual(by_server[0]["service_name"], "qwen-chat-b")

        by_status = invoke_tool(self.db, "list_deployments", {"status": "running"})
        self.assertEqual(len(by_status), 1)
        self.assertEqual(by_status[0]["service_name"], "qwen-chat")

        by_model = invoke_tool(self.db, "list_deployments", {"model_id": self.model.id})
        self.assertEqual(len(by_model), 2)

        none_hit = invoke_tool(self.db, "list_deployments", {"status": "unknown"})
        self.assertEqual(none_hit, [])

    def test_list_deployments_limit_truncates_with_flag(self):
        """limit 截断时返回 _total/_truncated 提示。"""
        for i in range(3):
            self.db.add(Deployment(
                service_name=f"x-{i}", server_id=self.server.id,
                model_id=self.model.id, image="vllm:latest",
                port=34010 + i, gpus="0", status="running",
            ))
        self.db.commit()
        result = invoke_tool(self.db, "list_deployments", {"limit": 2})
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["_total"], 4)
        self.assertTrue(result[0]["_truncated"])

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

    def test_estimate_model_cards_per_gpu_type(self):
        # 同一模型在不同机型上分别估算：A800→2 卡；H20→1 卡；未知→None
        h20 = Server(name="gpu-h20", ip="10.0.0.2", ssh_user="root", gpu_count=8,
                     gpu_name="H20", gpu_memory_mi=96768)
        unknown = Server(name="gpu-x", ip="10.0.0.3", ssh_user="root", gpu_count=4)
        self.db.add_all([h20, unknown]); self.db.commit()
        self.db.refresh(h20); self.db.refresh(unknown)
        self.server.gpu_name = "NVIDIA A800-SXM4-80GB"
        self.server.gpu_memory_mi = 81920
        self.model.weight_bytes = 70_000_000_000
        self.db.commit()

        result = invoke_tool(self.db, "estimate_model_cards", {"model_id": self.model.id})
        by_name = {e["gpu_name"]: e for e in result["estimates"]}
        # gpu_name 已归并为短名（NVIDIA A800-SXM4-80GB → A800），原值在 gpu_name_raw
        self.assertEqual(by_name["A800"]["cards"], 2)
        self.assertEqual(by_name["A800"]["gpu_name_raw"], "NVIDIA A800-SXM4-80GB")
        self.assertEqual(by_name["H20"]["cards"], 1)
        # gpu_name 缺失的机器 → 归并为 "unknown"，cards 为 None
        self.assertIsNone(by_name["unknown"]["cards"])

    def test_estimate_model_cards_no_inference_by_default(self):
        # 默认（refresh=false）不做名字推断，weight_bytes 留空等用户实测
        self.model.name = "Llama-3-70B"
        self.model.weight_bytes = None
        self.model.path = None
        self.db.commit()
        result = invoke_tool(self.db, "estimate_model_cards", {"model_id": self.model.id})
        self.assertIsNone(result["weight_bytes"])

    def test_estimate_model_cards_uses_location_size(self):
        # 实际查询：discovery 历史记录的 size_bytes 反写 weight_bytes
        from database.models import ModelLocation
        self.model.weight_bytes = None
        self.model.path = None
        self.db.add(ModelLocation(
            model_id=self.model.id, server_id=self.server.id,
            path="/data/models/qwen", source="discovered",
            size_bytes=70_500_000_000, verified=1,
        ))
        self.db.commit()
        result = invoke_tool(self.db, "estimate_model_cards", {"model_id": self.model.id})
        self.assertEqual(result["weight_bytes"], 70_500_000_000)
        self.assertEqual(result["weight_source"], "measured")

    def test_discover_model_locations_returns_proposal_inputs(self):
        # 用户说"添加模型 X"前应先调用此工具获取真实位置
        result = invoke_tool(self.db, "discover_model_locations", {"name": "some-model"})
        self.assertIn("servers", result)
        self.assertIn("hint", result)
        # ssh 不可达（测试 stub server），但应优雅返回而非抛错
        self.assertIsInstance(result["servers"], list)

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
        # weight_bytes 不做名字推断（猜测值不能作为部署依据）；用户未提供则留空
        self.assertNotIn("weight_bytes", result["params"])

    def test_prepare_create_model_passes_user_weight(self):
        # 用户显式提供 weight_bytes 时透传
        result = invoke_tool(
            self.db,
            "prepare_create_model",
            {"name": "Qwen2.5-32B-Instruct-AWQ", "weight_bytes": 16_400_000_000},
        )
        self.assertEqual(result["params"]["weight_bytes"], 16_400_000_000)

    def test_prepare_create_model_carries_discovered_locations(self):
        # 发现阶段的命中结果必须能原样带进提案，确认执行后才能登记 ModelLocation
        result = invoke_tool(
            self.db,
            "prepare_create_model",
            {
                "name": "Qwen3.6-35B-A3B",
                "weight_bytes": 71_926_856_475,
                "gpu_required": 2,
                "discovered_locations": [
                    {
                        "server_id": 6,
                        "path": "/data/models/Qwen3.6-35B-A3B",
                        "size_bytes": 71_926_856_475,
                    }
                ],
            },
        )
        locs = result["params"]["discovered_locations"]
        self.assertEqual(len(locs), 1)
        self.assertEqual(locs[0]["server_id"], 6)
        self.assertEqual(locs[0]["path"], "/data/models/Qwen3.6-35B-A3B")
        self.assertEqual(locs[0]["size_bytes"], 71_926_856_475)

    def test_prepare_create_model_drops_invalid_locations(self):
        # 缺 server_id 或 path 的项要被静默过滤，不应抛错
        result = invoke_tool(
            self.db,
            "prepare_create_model",
            {
                "name": "Bad-Model",
                "discovered_locations": [
                    {"path": "/data/models/Bad-Model"},  # 缺 server_id
                    {"server_id": 6},                    # 缺 path
                    "not-a-dict",
                    {"server_id": 6, "path": "/data/models/Good-Model"},
                ],
            },
        )
        self.assertIn("discovered_locations", result["params"])
        self.assertEqual(len(result["params"]["discovered_locations"]), 1)
        self.assertEqual(result["params"]["discovered_locations"][0]["server_id"], 6)

    def test_prepare_create_model_no_locations_kept_clean(self):
        # 未传 discovered_locations 时不应出现该字段
        result = invoke_tool(self.db, "prepare_create_model", {"name": "Plain-Model"})
        self.assertNotIn("discovered_locations", result["params"])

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
