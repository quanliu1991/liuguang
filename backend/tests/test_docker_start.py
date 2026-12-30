import json
import shlex
import unittest

from services.deploy_service import (
    _discover_served_model_ids,
    _probe_service_request,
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

    def test_restart_banner_without_error_line_gives_neutral_advice(self):
        """未知原因失败（无已知错误特征）：给中性排查指引，不再误导成端口问题。"""
        log = "(APIServer pid=1) INFO non-default args: {'port': 42002, 'runner': 'pooling'}"
        self.assertFalse(_startup_log_is_fatal(log))
        text = format_startup_failure(log, port=42002)
        self.assertIn("修改建议:", text)
        # 不再出现误导性的「换端口」建议
        self.assertNotIn("换一个端口", text)
        self.assertIn("宿主机内存", text)
        self.assertIn("问题日志:", text)
        self.assertIn("non-default args", text)

    def test_engine_init_failure_advises_oom_and_spec_decode(self):
        """EngineCore 初始化失败（worker 被 OOM 杀时仅有这条笼统日志）。"""
        log = "\n".join([
            "(APIServer pid=1) INFO ▄▄ ▄█ banner",
            "(EngineCore pid=349) ERROR [core.py:1433] EngineCore failed to start.",
            "(EngineCore pid=349) RuntimeError: Engine core initialization failed. See root cause above.",
        ])
        text = format_startup_failure(log, port=34134)
        self.assertIn("宿主机内存不足", text)
        self.assertIn("speculative-config", text)
        self.assertTrue(_startup_log_is_fatal(log))

    def test_detect_host_oom_by_inspect_flag(self):
        from unittest.mock import MagicMock

        from services.deploy_service import _detect_host_oom

        ssh = MagicMock()
        ssh.exec_command.side_effect = [
            (0, "true running\n", ""),
            (0, "总内存 125GB, 已用 13GB, 可用 112GB", ""),
        ]
        self.assertIn("OOM Killer", _detect_host_oom(ssh, "x"))

    def test_detect_host_oom_negative(self):
        from unittest.mock import MagicMock

        from services.deploy_service import _detect_host_oom

        ssh = MagicMock()
        ssh.exec_command.return_value = (0, "false running\n", "")
        self.assertEqual(_detect_host_oom(ssh, "x"), "")

    def test_detect_host_oom_via_dmesg_when_unmarked(self):
        from unittest.mock import MagicMock

        from services.deploy_service import _detect_host_oom

        ssh = MagicMock()
        ssh.exec_command.side_effect = [
            (0, "false exited\n", ""),
            (0, "Out of memory: Killed process 81399 (VLLM::Worker_TP)", ""),
            (0, "总内存 125GB", ""),
        ]
        self.assertIn("OOM Killer", _detect_host_oom(ssh, "x"))

    def test_rewrite_listen_port_to_allocated_port(self):
        rewritten = _rewrite_vllm_command(
            ["--model", "/workspace/models/Qwen", "--port", "34001"],
            "/data/models/Qwen",
            "/workspace/Qwen",
            35006,
        )
        self.assertEqual(rewritten[rewritten.index("--port") + 1], "35006")
        self.assertEqual(rewritten[rewritten.index("--model") + 1], "/workspace/models/Qwen")

    def test_rewrite_equals_form_listen_port(self):
        rewritten = _rewrite_vllm_command(
            ["--model", "/workspace/models/Qwen", "--port=18401"],
            "/data/models/Qwen",
            "/workspace/Qwen",
            35006,
        )
        self.assertIn("--port=35006", rewritten)
        self.assertNotIn("--port=18401", rewritten)


class ProbeServiceRequestTest(unittest.TestCase):
    """部署等待探测：先 GET /v1/models 拿真实 served id，再 POST 验证。

    背景：克隆部署带 --served-model-name qwen3.6-35b-a3b 时，用平台登记名
    Qwen3.6-35B-A3B 探测永远 404，600s 超时后好容器被 docker rm -f 误删。
    """

    @staticmethod
    def _make_ssh(models_body, post_codes):
        """models_body=None 表示 /v1/models 不可用（加载中/连不上）。"""
        calls = {"models": 0, "post": 0, "post_bodies": []}

        class FakeSSH:
            def exec_command(self, command, timeout=30):
                if "/v1/models" in command and "http_code" not in command:
                    calls["models"] += 1
                    if models_body is None:
                        return 28, "", "connect refused"
                    return 0, models_body, ""
                if "http_code" in command:
                    idx = min(calls["post"], len(post_codes) - 1)
                    calls["post"] += 1
                    if "-d " in command:
                        calls["post_bodies"].append(command.split("-d ", 1)[1])
                    return 0, post_codes[idx], ""
                raise AssertionError(f"unexpected command: {command}")

        return FakeSSH(), calls

    def test_uses_served_model_id_from_v1_models(self):
        """served 名与登记名不同：探测必须用 /v1/models 返回的真实 id。"""
        body = json.dumps({"data": [{"id": "qwen3.6-35b-a3b"}]})
        ssh, calls = self._make_ssh(body, post_codes=["200"])
        ok = _probe_service_request(ssh, 34003, "chat", "Qwen3.6-35B-A3B", "")
        # 返回值是探测成功的模型 id（供回写 detected_model_name）
        self.assertEqual(ok, "qwen3.6-35b-a3b")
        self.assertGreaterEqual(calls["models"], 1)
        # POST 体里必须用的是真实 served id，而不是登记名
        self.assertEqual(calls["post"], 1)
        self.assertTrue(
            all("qwen3.6-35b-a3b" in b for b in calls["post_bodies"]),
            f"POST 应使用 served id，实际请求体: {calls['post_bodies']}",
        )
        self.assertFalse(
            any("Qwen3.6-35B-A3B" in b for b in calls["post_bodies"]),
            "POST 不应再使用登记名",
        )

    def test_falls_back_to_registered_name_when_models_unavailable(self):
        """/v1/models 还没起来（模型加载中）：回退旧候选，不误判失败。"""
        ssh, calls = self._make_ssh(None, post_codes=["000", "200"])
        ok = _probe_service_request(ssh, 34003, "chat", "Qwen3.6-35B-A3B", "")
        # 两个候选（/workspace/<name>、<name>），第二个 200 → 返回该候选 id
        self.assertEqual(ok, "Qwen3.6-35B-A3B")
        self.assertEqual(calls["post"], 2)

    def test_all_candidates_fail_returns_none(self):
        """所有候选都 404/连不上 → None（调用方继续轮询）。"""
        ssh, calls = self._make_ssh(None, post_codes=["404", "404"])
        ok = _probe_service_request(ssh, 34003, "chat", "Qwen3.6-35B-A3B", "")
        self.assertIsNone(ok)

    def test_discover_served_model_ids_parses_and_ignores_garbage(self):
        body = json.dumps({"data": [{"id": "a"}, {"id": "  "}, "junk", {"no": "id"}]})
        ssh, _ = self._make_ssh(body, post_codes=[])
        ids = _discover_served_model_ids(ssh, 34003, "")
        self.assertEqual(ids, ["a"])
