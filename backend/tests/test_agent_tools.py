import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, ImageVersion, Model, RecipeCache, Server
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
        """摘要不包含 api_key（敏感信息不应进智能体上下文）。"""
        result = invoke_tool(self.db, "list_deployments", {})
        self.assertEqual(result[0]["service_name"], "qwen-chat")
        self.assertNotIn("api_key", result[0])

    def test_list_deployments_strips_yaml_content(self):
        """yaml_content 不应进入智能体上下文（几百 KB 噪声）。"""
        self.deploy.yaml_content = "name: qwen-chat\nimage: vllm:latest\n" * 100
        self.db.commit()
        result = invoke_tool(self.db, "list_deployments", {})
        self.assertEqual(len(result), 1)
        self.assertNotIn("yaml_content", result[0])
        self.assertIn("service_name", result[0])
        self.assertIn("status", result[0])

    def test_list_deployments_brief_keys_and_iso_datetime(self):
        """摘要只保留 10 个核心字段；created_at 转 ISO 字符串（JSON 可序列化）。"""
        import json as _json
        result = invoke_tool(self.db, "list_deployments", {})
        self.assertEqual(len(result), 1)
        row = result[0]
        # 核心字段必须存在
        for k in ("id", "service_name", "server_id", "model_id", "model_name",
                  "image", "port", "gpus", "status", "service_type", "created_at"):
            self.assertIn(k, row, f"缺少字段 {k}")
        # 冗余字段不应出现
        for k in ("yaml_content", "api_key", "extra_env", "from_source",
                  "detected_model_name", "template_name", "health_status",
                  "health_reachability", "health_url", "probe_endpoint",
                  "consul_token_source", "consul_host", "consul_port",
                  "allow_consul", "protocol"):
            self.assertNotIn(k, row, f"冗余字段 {k} 出现在摘要")
        # created_at 是字符串（JSON 兼容），不是 datetime 对象
        self.assertIsInstance(row["created_at"], str)
        # 整行必须能 json.dumps（之前 append_event 在这里崩掉）
        _json.dumps({"result": row})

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

    def test_append_event_accepts_datetime_payload(self):
        """回归：append_event 收到含 datetime 的 payload 不应抛
        'Object of type datetime is not JSON serializable'。

        背景：list_deployments 返回带 created_at: datetime 的 dict，
        orchestrator 把它作为 tool.completed 的 result 传给 append_event，
        旧版 json.dumps 没传 default=str 直接崩。
        """
        import datetime as _dt
        from api.agent import append_event
        from database.models import AgentConversation, AgentEvent

        conv = AgentConversation(title="t", status="active")
        self.db.add(conv)
        self.db.commit()
        self.db.refresh(conv)

        payload_with_dt = {
            "tool_name": "list_deployments",
            "result": [{"id": 1, "created_at": _dt.datetime(2026, 9, 17, 12, 0, 0)}],
        }
        event = append_event(self.db, conv.id, "tool.completed", payload_with_dt)
        self.assertIsInstance(event, AgentEvent)
        self.assertIn("created_at", event.payload)
        self.assertIn("2026-09-17", event.payload)

    def test_prepare_deployment_requires_ids(self):
        with self.assertRaises(ToolError):
            invoke_tool(self.db, "prepare_deployment", {"service_name": "x"})

    def test_prepare_deployment_returns_proposal_params(self):
        with patch(
            "services.agent.tools.registry.get_gpu_status",
            return_value=[{"gpu": 2, "used": 0, "total": 81920, "free": True}, {"gpu": 3, "used": 0, "total": 81920, "free": True}],
        ):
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

    def test_get_logs_returns_removed_when_deployment_is_gone(self):
        result = invoke_tool(self.db, "get_logs", {"deployment_id": 99999})
        self.assertFalse(result["found"])
        self.assertEqual(result["status"], "removed")
        self.assertIn("已不在库里", result["error"])

    def test_get_deploy_progress_returns_removed_when_deployment_is_gone(self):
        result = invoke_tool(self.db, "get_deploy_progress", {"deployment_id": 99999})
        self.assertFalse(result["found"])
        self.assertEqual(result["status"], "removed")
        self.assertIn("已不在库里", result["message"])

    def test_prepare_deployment_warns_when_image_must_be_pulled(self):
        local = ["vllm/vllm-openai:v0.17.0", "hb-serve:2024"]
        with patch(
            "services.agent.tools.registry.list_server_runtime_images",
            return_value=(local, None),
        ), patch(
            "services.agent.tools.registry.get_gpu_status",
            return_value=[{"gpu": 2, "used": 0, "total": 81920, "free": True}, {"gpu": 3, "used": 0, "total": 81920, "free": True}],
        ):
            result = invoke_tool(
                self.db,
                "prepare_deployment",
                {
                    "service_name": "qwen-new",
                    "server_id": self.server.id,
                    "model_id": self.model.id,
                    "image": "vllm/vllm-openai:v0.20.2",
                    "port": 34002,
                    "gpus": "2,3",
                },
            )
        text = "\n".join(result["warnings"])
        self.assertIn("需要较长时间", text)
        self.assertIn("vllm/vllm-openai:v0.17.0", text)

    def test_list_servers_marks_gpu_available_as_snapshot(self):
        """gpu_available 必须带快照提示，防止智能体拿旧值回答现状。"""
        result = invoke_tool(self.db, "list_servers", {})
        self.assertIn("gpu_available_note", result[0])
        self.assertIn("get_gpu_status", result[0]["gpu_available_note"])

    def test_prepare_deployment_warns_when_explicit_gpus_occupied(self):
        """显式指定的卡实时被占 → 提案 warnings 标注，执行前就能看到。"""
        busy = [{"gpu": i, "used": 80000, "total": 81920, "free": False} for i in range(8)]
        with patch("services.agent.tools.registry.get_gpu_status", return_value=busy):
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
        text = "\n".join(result["warnings"])
        self.assertIn("已被占用", text)
        self.assertIn("2,3", text)

    def test_prepare_deployment_warns_when_auto_pick_insufficient(self):
        """自动挑卡模式空闲不足 → 提案 warnings 标注缺口。"""
        gpus = [{"gpu": i, "used": 0 if i == 0 else 80000, "total": 81920, "free": i == 0} for i in range(8)]
        with patch("services.agent.tools.registry.get_gpu_status", return_value=gpus):
            result = invoke_tool(
                self.db,
                "prepare_deployment",
                {
                    "service_name": "qwen-auto",
                    "server_id": self.server.id,
                    "model_id": self.model.id,
                    "image": "vllm:latest",
                    "port": 34003,
                },
            )
        text = "\n".join(result["warnings"])
        self.assertIn("空闲 GPU 不足", text)
        self.assertIn("仅 1 张空闲", text)

    def test_prepare_deployment_gpu_probe_failure_adds_warning_not_error(self):
        """SSH 失败不阻断提案，只降级提示。"""
        with patch("services.agent.tools.registry.get_gpu_status", side_effect=TimeoutError("ssh down")):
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
        text = "\n".join(result["warnings"])
        self.assertIn("GPU 实时空闲检测失败", text)

    def test_adapt_recipe_free_gpu_count_uses_correct_fields(self):
        """adapt_recipe 的空闲卡统计必须匹配 get_gpu_status 真实字段（free）。"""
        gpus = [{"gpu": i, "used": 80000 if i < 4 else 0, "total": 81920, "free": i >= 4} for i in range(8)]
        payload = {
            "meta": {"title": "T", "hardware": {}},
            "model": {"model_id": "x/M", "min_vllm_version": "0.9.0", "base_args": []},
            "variants": {"default": {"vram_minimum_gb": 100}},
            "features": {},
        }
        import json as _json

        self.db.add(RecipeCache(slug="x/M", provider="x", title="T", payload=_json.dumps(payload)))
        self.db.commit()
        with patch("services.recipes_service.build_deploy_suggestion", return_value={"slug": "x/M"}), patch(
            "services.gpu_service.get_gpu_status", return_value=gpus
        ), patch("services.recipes_service.get_recipe", return_value=payload):
            result = invoke_tool(self.db, "adapt_recipe", {"slug": "x/M", "server_id": self.server.id})
        self.assertEqual(result["free_gpu_count"], 4)
        self.assertEqual(result["free_gpu_ids"], ["4", "5", "6", "7"])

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

    def test_get_deployment_is_allowlisted(self):
        names = get_tool_names()
        self.assertIn("get_deployment", names)
        result = invoke_tool(self.db, "get_deployment", {"deployment_id": self.deploy.id})
        self.assertEqual(result["id"], self.deploy.id)
        self.assertEqual(result["service_name"], "qwen-chat")
        self.assertNotEqual(result.get("api_key"), "sk-deploy")

    def test_clip_keeps_structured_list(self):
        from services.agent.tools.registry import _clip
        from services.agent.constants import MAX_TOOL_OUTPUT_CHARS

        rows = [{"id": i, "service_name": f"svc-{i}-" + ("x" * 80)} for i in range(200)]
        clipped = _clip(rows)
        self.assertIsInstance(clipped, list)
        self.assertGreater(len(clipped), 0)
        self.assertIsInstance(clipped[0], dict)
        self.assertIn("id", clipped[0])
        encoded = __import__("json").dumps(clipped, ensure_ascii=False)
        self.assertLessEqual(len(encoded), MAX_TOOL_OUTPUT_CHARS + 80)

    def test_connection_info_keeps_key_status_fields(self):
        result = invoke_tool(self.db, "get_connection_info", {"deployment_id": self.deploy.id})
        self.assertTrue(result["has_api_key"])
        self.assertNotEqual(result["api_key_masked"], "[REDACTED]")
        self.assertNotEqual(result["api_key_hint"], "[REDACTED]")
        self.assertNotIn("sk-deploy", str(result))


if __name__ == "__main__":
    unittest.main()
