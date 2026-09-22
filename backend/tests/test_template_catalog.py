import unittest

import yaml

from services.deploy_service import build_docker_run_command
from services.template_service import TemplateService


class TemplateCatalogTests(unittest.TestCase):
    def setUp(self):
        self.service = TemplateService()

    def test_public_names_are_unique_and_only_three_are_deployable(self):
        names = [item.name for item in self.service.list_templates()]
        self.assertEqual(len(names), len(set(names)))
        deployable = {item.name for item in self.service.list_deployable()}
        self.assertEqual(deployable, {"hb-serve-chat", "vllm-chat", "vllm-embedding"})

    def test_file_stem_chat_is_not_a_template_name(self):
        self.assertIsNone(self.service.get_template("chat"))

    def test_vllm_chat_renders_serve_command(self):
        content = self.service.render_template("vllm-chat", {
            "image": "example/vllm:v0.20.2",
            "service_name": "qwen",
            "model_path": "/data/models/Qwen",
            "model_name": "Qwen",
            "port": 34016,
            "tp_size": 2,
            "MODEL": "/workspace/Qwen",
            "PORT": 34016,
            "gpu_list": ["0", "1"],
            "is_vllm_serve_style": True,
            "vllm_command": [],
            "key_path": "",
            "extra_volumes": [],
            "extra_env_list": [],
        })
        spec = yaml.safe_load(content)
        self.assertEqual(spec["command"][0], "/workspace/Qwen")
        self.assertIn("--port", spec["command"])
        self.assertNotIn("python3", spec["command"])
        command = build_docker_run_command(content)
        self.assertIn("--runtime", command)
        self.assertIn("nvidia", command)
        self.assertIn("NVIDIA_VISIBLE_DEVICES=0,1", command)
        self.assertNotIn("das-start", command)

    def test_hb_serve_template_has_no_hardcoded_secret(self):
        content = self.service.render_template("hb-serve-chat", {
            "image": "example/hb-serve:1",
            "service_name": "hn",
            "model_path": "/data/models/HengNao",
            "model_name": "HengNao",
            "port": 34001,
            "tp_size": 2,
            "MODEL": "/workspace/HengNao",
            "PORT": 34001,
            "TENSOR_PARALLEL_SIZE": 2,
            "gpu_list": ["0", "1"],
            "key_path": "",
            "extra_volumes": [],
            "extra_env_list": [],
        })
        self.assertNotIn("MINIO_SECRET_KEY", content)
        self.assertNotIn("config:", content)
        spec = yaml.safe_load(content)
        self.assertEqual(spec["command"], ["bash", "/workspace/hb-serve/run.sh"])
        self.assertNotIn("/opt/runtime_data", " ".join(spec["volumes"]))

    def test_infer_template_from_image_and_reject_unsupported(self):
        self.assertEqual(
            self.service.infer_template_name("swr.example/vllm/vllm-openai:v0.20.2", "chat"),
            "vllm-chat",
        )
        self.assertEqual(
            self.service.infer_template_name("example/vllm-openai:v1", "embedding"),
            "vllm-embedding",
        )
        self.assertEqual(
            self.service.infer_template_name("example/hb-serve-chat-gpu:1", "chat"),
            "hb-serve-chat",
        )
        with self.assertRaises(ValueError):
            self.service.resolve_deploy_template("ascend-chat", "example/vllm:1", "chat")
        with self.assertRaises(ValueError):
            self.service.resolve_deploy_template("", "example/cuda:1", "chat")


if __name__ == "__main__":
    unittest.main()
