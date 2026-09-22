import shlex
import unittest

from services.deploy_service import _rewrite_vllm_command, build_docker_run_command


class DockerStartTest(unittest.TestCase):
    def test_build_docker_run_does_not_call_das_start(self):
        yaml_content = """
type: container
image: vllm/vllm-openai:v0.20.2
name: qwen-clone
network: host
volumes:
  - /data/models:/workspace/models
  - /opt/models/chat_template.jinja:/chat_template.jinja:ro
environment:
  - PORT=35006
restart: always
shm_size: 10g
command: ["--model", "/workspace/models/Qwen3.6-35B-A3B", "--port", "35006"]
require:
  gpus:
    device: ['0', '1']
"""
        command = build_docker_run_command(yaml_content)
        self.assertNotIn("das-start", command)
        args = shlex.split(command.split(";", 1)[1])
        self.assertEqual(args[:4], ["docker", "run", "-d", "--name"])
        self.assertIn("qwen-clone", args)
        self.assertNotIn("--gpus", args)
        self.assertIn("--runtime", args)
        self.assertIn("nvidia", args)
        self.assertIn("NVIDIA_VISIBLE_DEVICES=0,1", args)
        self.assertIn("--network", args)
        self.assertIn("host", args)
        self.assertIn("/data/models:/workspace/models", args)
        self.assertIn("--port", args)
        self.assertIn("35006", args)
        self.assertTrue(command.startswith("docker rm -f"))

    def test_rewrite_listen_port_to_allocated_port(self):
        rewritten = _rewrite_vllm_command(
            ["--model", "/workspace/models/Qwen", "--port", "34001"],
            "/data/models/Qwen",
            "/workspace/Qwen",
            35006,
        )
        self.assertEqual(rewritten[rewritten.index("--port") + 1], "35006")
        self.assertEqual(rewritten[rewritten.index("--model") + 1], "/workspace/models/Qwen")
