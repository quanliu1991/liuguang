import json
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, RecipeCache, Server
from services.agent.tools.registry import (
    READ_ONLY_TOOLS,
    ToolError,
    get_openai_tools,
    get_tool_names,
    invoke_tool,
)

RECIPE_PAYLOAD = {
    "meta": {
        "title": "DeepSeek-V3",
        "slug": "deepseek-v3",
        "provider": "DeepSeek",
        "description": "671B MoE FP8",
        "tasks": ["text"],
        "hardware": {"h200": "verified", "b200": "verified"},
    },
    "model": {
        "model_id": "deepseek-ai/DeepSeek-V3",
        "min_vllm_version": "0.12.0",
        "parameter_count": "671B",
        "context_length": 163840,
        "base_args": ["--trust-remote-code", "--enable-expert-parallel"],
    },
    "features": {
        "tool_calling": {"args": ["--enable-auto-tool-choice", "--tool-call-parser", "deepseek_v3"]},
    },
    "variants": {
        "default": {"precision": "fp8", "vram_minimum_gb": 805},
        "fp4": {"model_id": "nvidia/DeepSeek-V3-FP4", "precision": "fp4", "vram_minimum_gb": 403},
    },
    "compatible_strategies": ["single_node_tp"],
}


def _make_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class AgentRecipeToolsTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(
            name="gpu-a800",
            ip="10.0.0.1",
            ssh_user="root",
            gpu_name="NVIDIA A800-SXM4-80GB",
            gpu_memory_mi=81920,
            gpu_count=8,
        )
        self.db.add(self.server)
        self.db.add(RecipeCache(
            slug="deepseek-ai/DeepSeek-V3",
            provider="DeepSeek",
            title="DeepSeek-V3",
            payload=json.dumps(RECIPE_PAYLOAD),
        ))
        self.db.commit()
        self.db.refresh(self.server)

    def tearDown(self):
        self.db.close()

    def test_new_tools_registered(self):
        names = get_tool_names()
        self.assertIn("list_recipes", names)
        self.assertIn("get_recipe", names)
        self.assertIn("adapt_recipe", names)
        # 只读集合包含两个查询工具；adapt_recipe 幂等不进 READ_ONLY（同 discover_model_locations 档位）
        self.assertIn("list_recipes", READ_ONLY_TOOLS)
        self.assertIn("get_recipe", READ_ONLY_TOOLS)
        self.assertNotIn("adapt_recipe", READ_ONLY_TOOLS)

    def test_openai_tool_schemas(self):
        tools = {t["function"]["name"]: t["function"] for t in get_openai_tools()}
        self.assertIn("adapt_recipe", tools)
        params = tools["adapt_recipe"]["parameters"]
        self.assertEqual(params["required"], ["slug", "server_id"])
        self.assertTrue(tools["adapt_recipe"]["description"])

    def test_list_recipes_tool(self):
        result = invoke_tool(self.db, "list_recipes", {})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["slug"], "deepseek-ai/DeepSeek-V3")

    def test_get_recipe_tool(self):
        result = invoke_tool(self.db, "get_recipe", {"slug": "deepseek-ai/DeepSeek-V3"})
        self.assertEqual(result["model"]["model_id"], "deepseek-ai/DeepSeek-V3")
        with self.assertRaises(ToolError):
            invoke_tool(self.db, "get_recipe", {"slug": "nope/x"})

    def test_adapt_recipe_tool_baseline(self):
        with patch("services.gpu_service.get_gpu_status") as mock_gpu:
            # mock 使用 get_gpu_status 真实返回契约（gpu/used/total/free），
            # 防止统计逻辑与真实字段名再次脱节
            mock_gpu.return_value = [
                {"gpu": 0, "used": 0, "total": 81920, "free": True},
                {"gpu": 1, "used": 50000, "total": 81920, "free": False},
            ]
            result = invoke_tool(
                self.db,
                "adapt_recipe",
                {"slug": "deepseek-ai/DeepSeek-V3", "server_id": self.server.id, "variant": "fp4"},
            )
        # A800: ceil((403+15)/80) = 6 卡
        self.assertEqual(result["cards"], 6)
        self.assertTrue(result["hardware_gaps"])  # A800 不在 h200/b200 列表
        self.assertEqual(result["free_gpu_count"], 1)
        self.assertEqual(result["free_gpu_ids"], ["0"])
        self.assertEqual(result["recipe_summary"]["all_variants"], ["default", "fp4"])
        self.assertIn("--enable-expert-parallel", result["vllm_args"])

    def test_adapt_recipe_tool_missing_server(self):
        with self.assertRaises(ToolError):
            invoke_tool(self.db, "adapt_recipe", {"slug": "deepseek-ai/DeepSeek-V3", "server_id": 999})


if __name__ == "__main__":
    unittest.main()
