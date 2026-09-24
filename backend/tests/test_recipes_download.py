import json
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, DownloadTask, Model, ModelLocation, RecipeCache, Server
from services.download_task_service import (
    _apply_image_mirror,
    _repo_display_name,
    parse_progress_from_log,
    task_to_dict,
)


RECIPE_YAML = """
meta:
  title: "DeepSeek-V3"
  slug: "deepseek-v3"
  provider: "DeepSeek"
  description: "671B MoE with native FP8 weights."
  tasks:
    - text
  hardware:
    h200: verified
    b200: verified
    mi300x: verified
model:
  model_id: "deepseek-ai/DeepSeek-V3"
  min_vllm_version: "0.12.0"
  parameter_count: "671B"
  context_length: 163840
  base_args:
    - "--trust-remote-code"
    - "--enable-expert-parallel"
features:
  tool_calling:
    description: "tool calls"
    args:
      - "--enable-auto-tool-choice"
      - "--tool-call-parser"
      - "deepseek_v3"
  reasoning:
    description: "thinking"
    args:
      - "--reasoning-parser"
      - "deepseek_v3"
variants:
  default:
    precision: fp8
    vram_minimum_gb: 805
    description: "Native FP8 on 8xH200"
  fp4:
    model_id: "nvidia/DeepSeek-V3-FP4"
    precision: fp4
    vram_minimum_gb: 403
compatible_strategies:
  - single_node_tp
  - multi_node_tp_pp
"""


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _seed_recipe(db, slug="deepseek-ai/DeepSeek-V3"):
    import yaml

    payload = yaml.safe_load(RECIPE_YAML)
    db.add(RecipeCache(
        slug=slug,
        provider=payload["meta"]["provider"],
        title=payload["meta"]["title"],
        payload=json.dumps(payload),
    ))
    db.commit()


class DownloadTaskHelperTest(unittest.TestCase):
    def test_repo_display_name(self):
        self.assertEqual(_repo_display_name("Qwen/Qwen3-32B"), "Qwen3-32B")
        self.assertEqual(_repo_display_name("deepseek-ai/DeepSeek-V3"), "DeepSeek-V3")
        self.assertEqual(_repo_display_name("plain-name"), "plain-name")

    def test_apply_image_mirror_adds_prefix_for_bare_ref(self):
        with patch.dict("os.environ", {"LIUGUANG_VLLM_IMAGE_MIRROR": "mirror.example.com/proxy"}):
            self.assertEqual(
                _apply_image_mirror("vllm/vllm-openai:v0.17.0"),
                "mirror.example.com/proxy/vllm/vllm-openai:v0.17.0",
            )

    def test_apply_image_mirror_keeps_explicit_registry(self):
        with patch.dict("os.environ", {"LIUGUANG_VLLM_IMAGE_MIRROR": "mirror.example.com/proxy"}):
            self.assertEqual(
                _apply_image_mirror("swr.cn-north-4.myhuaweicloud.com/x/vllm:v1"),
                "swr.cn-north-4.myhuaweicloud.com/x/vllm:v1",
            )

    def test_parse_progress_modelscope_percent(self):
        log = "Downloading [model-00001.safetensors]: 45.2%|...| 12.3G/27.2G"
        percent, done = parse_progress_from_log(log, "model")
        self.assertEqual(percent, 45)
        self.assertIsNone(done)

    def test_parse_progress_caps_at_99_until_done(self):
        log = "100.0% complete"
        percent, _ = parse_progress_from_log(log, "model")
        self.assertEqual(percent, 99)

    def test_parse_progress_image_done(self):
        percent, done = parse_progress_from_log("... Status: Downloaded newer image for x", "image")
        self.assertEqual(percent, 100)
        self.assertEqual(done, "done")

    def test_parse_progress_image_up_to_date(self):
        percent, done = parse_progress_from_log("Status: Image is up to date for x", "image")
        self.assertEqual(percent, 100)
        self.assertEqual(done, "done")

    def test_task_to_dict_shape(self):
        task = DownloadTask(kind="model", server_id=1, source_ref="Qwen/Qwen3-32B", dest_path="/opt/models/Qwen3-32B", status="running")
        payload = task_to_dict(task)
        self.assertEqual(payload["kind"], "model")
        self.assertEqual(payload["status"], "running")
        self.assertNotIn("pid", payload)  # pid 是内部字段，不进 API


class DownloadTaskCancelTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="gpu-a", ip="10.0.0.1", ssh_user="root", gpu_name="NVIDIA A800-SXM4-80GB", gpu_memory_mi=81920, gpu_count=8)
        self.db.add(self.server)
        self.db.commit()
        self.db.refresh(self.server)
        self.task = DownloadTask(kind="model", server_id=self.server.id, source_ref="Qwen/Qwen3-32B", status="running", pid=12345)
        self.db.add(self.task)
        self.db.commit()
        self.db.refresh(self.task)

    def tearDown(self):
        self.db.close()

    def test_cancel_running_task(self):
        from services.download_task_service import cancel_task

        with patch("services.download_task_service._ssh_for") as mock_ssh_cls:
            ssh = mock_ssh_cls.return_value
            ssh.exec_command.return_value = (0, "", "")
            result = cancel_task(self.db, self.task.id)
        self.assertTrue(result["canceled"])
        self.assertEqual(result["task"]["status"], "canceled")

    def test_cancel_done_task_noop(self):
        from services.download_task_service import cancel_task

        self.task.status = "done"
        self.db.commit()
        result = cancel_task(self.db, self.task.id)
        self.assertFalse(result["canceled"])


class RecipesServiceTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        _seed_recipe(self.db)
        # A800 80GB 机型
        self.server = Server(name="gpu-a800", ip="10.0.0.1", ssh_user="root", gpu_name="NVIDIA A800-SXM4-80GB", gpu_memory_mi=81920, gpu_count=8)
        self.db.add(self.server)
        self.db.commit()
        self.db.refresh(self.server)

    def tearDown(self):
        self.db.close()

    def test_list_recipes_filters_and_search(self):
        from services.recipes_service import list_recipes

        result = list_recipes(self.db)
        self.assertEqual(len(result["recipes"]), 1)
        brief = result["recipes"][0]
        self.assertEqual(brief["slug"], "deepseek-ai/DeepSeek-V3")
        self.assertEqual(brief["min_vram_gb"], 403)  # 取 variant 最小值（fp4=403）
        self.assertEqual(brief["hardware_verified"], ["b200", "h200", "mi300x"])

        self.assertEqual(len(list_recipes(self.db, provider="DeepSeek")["recipes"]), 1)
        self.assertEqual(len(list_recipes(self.db, provider="Qwen")["recipes"]), 0)
        self.assertEqual(len(list_recipes(self.db, search="deepseek")["recipes"]), 1)
        self.assertEqual(len(list_recipes(self.db, search="llama")["recipes"]), 0)
        self.assertEqual(len(list_recipes(self.db, task="text")["recipes"]), 1)
        self.assertEqual(len(list_recipes(self.db, task="image")["recipes"]), 0)

    def test_get_recipe(self):
        from services.recipes_service import get_recipe

        recipe = get_recipe(self.db, "deepseek-ai/DeepSeek-V3")
        self.assertIsNotNone(recipe)
        self.assertEqual(recipe["model"]["model_id"], "deepseek-ai/DeepSeek-V3")
        self.assertIsNone(get_recipe(self.db, "nope/nope"))

    def test_suggestion_a800_cards_and_gaps(self):
        from services.recipes_service import build_deploy_suggestion

        sug = build_deploy_suggestion(self.db, "deepseek-ai/DeepSeek-V3", self.server.id)
        # A800 80GB: ceil((805+15)/80) = 11 张 → 保留参考值但 basis 提示超规模
        self.assertEqual(sug["cards"], 11)
        self.assertIn("超出单机常见规模", sug["cards_basis"])
        self.assertTrue(sug["hardware_gaps"])  # A800 不在官方验证列表
        self.assertIn("A800", sug["hardware_gaps"][0])
        # 镜像 tag 带 v 前缀
        self.assertTrue(sug["image"].endswith("vllm-openai:v0.12.0"))
        # 模型源默认 ModelScope 同名
        self.assertEqual(sug["model_source"]["hub"], "modelscope")
        self.assertEqual(sug["model_source"]["repo_id"], "deepseek-ai/DeepSeek-V3")
        self.assertEqual(sug["model_name"], "DeepSeek-V3")

    def test_suggestion_fp4_variant_and_features(self):
        from services.recipes_service import build_deploy_suggestion

        sug = build_deploy_suggestion(
            self.db,
            "deepseek-ai/DeepSeek-V3",
            self.server.id,
            variant="fp4",
            features=["tool_calling", "reasoning"],
        )
        # A800 80GB: ceil((403+15)/80) = 6 张
        self.assertEqual(sug["cards"], 6)
        self.assertIn("--tensor-parallel-size=6", sug["vllm_args"])
        self.assertIn("--tool-call-parser", sug["vllm_args"])
        self.assertIn("deepseek_v3", sug["vllm_args"])
        self.assertIn("--reasoning-parser", sug["vllm_args"])
        # fp4 variant 换了 model_id
        self.assertEqual(sug["model_source"]["repo_id"], "nvidia/DeepSeek-V3-FP4")
        self.assertEqual(sug["model_name"], "DeepSeek-V3-FP4")

    def test_suggestion_h200_no_gap(self):
        from services.recipes_service import build_deploy_suggestion

        h200 = Server(name="gpu-h200", ip="10.0.0.2", ssh_user="root", gpu_name="NVIDIA H200", gpu_memory_mi=141312, gpu_count=8)
        self.db.add(h200)
        self.db.commit()
        self.db.refresh(h200)
        sug = build_deploy_suggestion(self.db, "deepseek-ai/DeepSeek-V3", h200.id)
        self.assertEqual(sug["hardware_gaps"], [])
        # H200 141GB: ceil((805+15)/137.99...) = 6
        self.assertEqual(sug["cards"], 6)

    def test_suggestion_unknown_gpu_memory(self):
        from services.recipes_service import build_deploy_suggestion

        unknown = Server(name="gpu-x", ip="10.0.0.3", ssh_user="root", gpu_name=None, gpu_memory_mi=None, gpu_count=4)
        self.db.add(unknown)
        self.db.commit()
        self.db.refresh(unknown)
        sug = build_deploy_suggestion(self.db, "deepseek-ai/DeepSeek-V3", unknown.id)
        self.assertIsNone(sug["cards"])
        self.assertIn("显存未知", sug["cards_basis"])

    def test_parse_recipe_yaml_rejects_invalid(self):
        from services.recipes_service import parse_recipe_yaml

        self.assertIsNone(parse_recipe_yaml("not: [valid"))
        self.assertIsNone(parse_recipe_yaml("meta:\n  title: x\nmodel: {}"))


if __name__ == "__main__":
    unittest.main()
