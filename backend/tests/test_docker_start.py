import shlex
import unittest

from services.deploy_service import (
    _rewrite_vllm_command,
    _search_model_on_server,
    _startup_log_is_fatal,
    build_docker_run_command,
    extract_problem_log,
    filter_runtime_images,
    format_startup_failure,
    image_is_present,
    missing_image_warning,
    pick_weighted_model_dir,
    startup_failure_advice,
)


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

    def test_gpus_mode_when_nvidia_runtime_is_not_registered(self):
        yaml_content = """
image: vllm/vllm-openai:v0.20.2
name: bge
require:
  gpus:
    device: ['2']
command: ["--task", "embedding"]
"""
        command = build_docker_run_command(yaml_content, gpu_mode="gpus")
        args = shlex.split(command.split(";", 1)[1])
        self.assertIn("--gpus", args)
        self.assertIn("device=2", args)
        self.assertNotIn("--runtime", args)
        self.assertNotIn("NVIDIA_VISIBLE_DEVICES=2", args)

    def test_empty_registered_dir_does_not_hide_the_weighted_twin(self):
        class FakeSSH:
            def exec_command(self, command, timeout=120):
                if command.startswith("find "):
                    return 0, "\n".join([
                        "/opt/qw3-5/Qwen3.6-35B-A3B",
                        "/opt/models/Qwen3.6-35B-A3B",
                        "/opt/qw3_5/Qwen3.6-35B-A3B",
                    ]), ""
                if "*.safetensors" in command and "/opt/qw3-5/" in command:
                    return 1, "", ""
                if "*.safetensors" in command:
                    return 0, "/opt/qw3_5/Qwen3.6-35B-A3B/model.safetensors", ""
                return 1, "", ""

        chosen = _search_model_on_server(
            FakeSSH(),
            "Qwen3.6-35B-A3B",
            preferred="/opt/qw3-5/Qwen3.6-35B-A3B",
        )
        self.assertEqual(chosen, "/opt/qw3_5/Qwen3.6-35B-A3B")

    def test_pick_weighted_dir_prefers_hyphen_underscore_twin(self):
        chosen = pick_weighted_model_dir(
            ["/opt/models/Qwen3.6-35B-A3B", "/opt/qw3_5/Qwen3.6-35B-A3B"],
            preferred="/opt/qw3-5/Qwen3.6-35B-A3B",
        )
        self.assertEqual(chosen, "/opt/qw3_5/Qwen3.6-35B-A3B")

    def test_missing_image_warning_lists_local_vllm_and_hb_serve(self):
        requested = "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/vllm/vllm-openai:v0.20.2"
        output = "\n".join([
            "vllm/vllm-openai:v0.17.0",
            "docker.das-security.cn/hb/hb-serve:1.2",
            "nginx:latest",
            "<none>:<none>",
        ])
        local = filter_runtime_images(output)
        self.assertEqual(local, ["vllm/vllm-openai:v0.17.0", "docker.das-security.cn/hb/hb-serve:1.2"])
        self.assertFalse(image_is_present(requested, local))
        self.assertTrue(image_is_present(requested, [requested]))
        self.assertTrue(image_is_present(requested, ["vllm/vllm-openai:v0.20.2"]))
        warning = missing_image_warning("63-L20-6卡", requested, local)
        self.assertIn("需要较长时间", warning)
        self.assertIn("vllm/vllm-openai:v0.17.0", warning)
        self.assertIn("hb-serve:1.2", warning)
        self.assertIsNone(missing_image_warning("63-L20-6卡", requested, [requested]))

    def test_port_in_use_advice_tells_user_to_change_port(self):
        log = "OSError: [Errno 98] Address already in use"
        advice = startup_failure_advice(log)
        self.assertIn("换一个端口", advice)

    def test_unrecognized_argument_advice_mentions_image(self):
        advice = startup_failure_advice("vllm: error: unrecognized arguments: --task embedding")
        self.assertIn("镜像", advice)

    def test_failure_text_leads_with_advice_and_keeps_the_error_line(self):
        log = "\n".join([
            "(APIServer pid=1) INFO utils.py ▄▄ ▄█ █ banner",
            "(APIServer pid=1) OSError: [Errno 98] Address already in use",
            "(APIServer pid=1) INFO utils.py non-default args: {'port': 42002}",
            "(APIServer pid=1) INFO utils.py ▀▀  ▀▀▀▀▀ banner",
        ])
        text = format_startup_failure(log, port=42002)
        self.assertTrue(text.startswith("修改建议:"))
        self.assertIn("当前端口是 42002", text)
        self.assertIn("换一个端口", text)
        self.assertLess(text.index("修改建议:"), text.index("问题日志:"))
        excerpt = extract_problem_log(log)
        self.assertIn("Address already in use", excerpt)
        self.assertNotIn("▄▄", excerpt)
        self.assertTrue(_startup_log_is_fatal(log))

    def test_restart_banner_without_error_line_still_advises_port_change(self):
        log = "(APIServer pid=1) INFO non-default args: {'port': 42002, 'runner': 'pooling'}"
        self.assertFalse(_startup_log_is_fatal(log))
        text = format_startup_failure(log, port=42002)
        self.assertIn("修改建议:", text)
        self.assertIn("42002", text)
        self.assertIn("换一个端口", text)
        self.assertIn("问题日志:", text)
        self.assertIn("non-default args", text)

    def test_rewrite_listen_port_to_allocated_port(self):
        rewritten = _rewrite_vllm_command(
            ["--model", "/workspace/models/Qwen", "--port", "34001"],
            "/data/models/Qwen",
            "/workspace/Qwen",
            35006,
        )
        self.assertEqual(rewritten[rewritten.index("--port") + 1], "35006")
        self.assertEqual(rewritten[rewritten.index("--model") + 1], "/workspace/models/Qwen")
