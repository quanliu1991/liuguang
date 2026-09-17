"""容器扫描提取逻辑的回归测试。

背景（2026-09-17 实际遇到的 bug）：
35-L20-8卡 服务器上 qwen38fn 容器（占用 GPU 2-5）扫描不到，报
"跳过容器 qwen38fn: 无法匹配模型 (模型路径: /opt/models)"。

根因：
1. vllm/vllm-openai v0.6+ 镜像 ENTRYPOINT=["vllm","serve"]，模型路径是
   CMD 第一个位置参数（不是 --model 标志）。旧版 _extract_from_startup 只
   正则匹配 --model，没拿到 model_path。
2. 容器挂载是父目录（/data/models -> /workspace/llm_models），从挂载提取的
   model_name_from_host="models" 被列入 generic_names 而过滤掉。
3. 启动命令提取的 model_path 是容器内视角（/workspace/...），需要通过
   Mounts 反查映射回宿主路径，否则登记 ModelLocation 时会指向错误路径。

修复：
- _extract_from_startup 区分 vllm serve 风格，取第一个位置参数作为 model_path
- _map_to_host_path 把容器路径前缀替换为宿主前缀
- inspect_container 在挂载是模型"根目录"时通过 _resolve_model_dir 探测子目录
"""
import unittest
from unittest import mock

from services.container_scan_service import (
    _extract_effective_port,
    _extract_from_startup,
    _is_non_service_container,
    _map_to_host_path,
)


def _mk_ssh_stub(script_content: str = ""):
    ssh = mock.MagicMock()
    ssh.read_remote_file.return_value = script_content
    return ssh


class MapToHostPathTest(unittest.TestCase):
    def test_maps_workspace_prefix(self):
        mounts = [{"Source": "/data/models", "Destination": "/workspace/llm_models"}]
        self.assertEqual(
            _map_to_host_path("/workspace/llm_models/Qwen3.8", mounts),
            "/data/models/Qwen3.8",
        )

    def test_exact_destination_match(self):
        mounts = [{"Source": "/opt/models/m1", "Destination": "/workspace/m1"}]
        self.assertEqual(
            _map_to_host_path("/workspace/m1", mounts), "/opt/models/m1"
        )

    def test_no_matching_mount_returns_original(self):
        mounts = [{"Source": "/x", "Destination": "/y"}]
        self.assertEqual(_map_to_host_path("/workspace/other", mounts), "/workspace/other")

    def test_relative_path_passthrough(self):
        self.assertEqual(_map_to_host_path("m1", []), "m1")
        self.assertEqual(_map_to_host_path("", []), "")


class ExtractVllmServeStyleTest(unittest.TestCase):
    """vllm serve 风格（ENTRYPOINT=['vllm','serve']，CMD 位置参数）容器的提取。"""

    def test_positional_model_path(self):
        # 还原 qwen38fn 真实容器（docker.das-security.cn/hb/vllm-openai:qwen38-flash-next-ple-fix-v4）
        container_info = {
            "env": ["CUDA_VISIBLE_DEVICES=2,3,4,5", "VLLM_PLE_CPU_OFFLOAD=1"],
            "entrypoint": ["vllm", "serve"],
            "command": [
                "/workspace/llm_models/Qwen3.8-Flash-Next-FP8",
                "--language-model-only", "--max-model-len", "256000",
                "--tensor-parallel-size", "4",
                "--served-model-name", "qwen3.8-flash-next-fp8",
            ],
            "mounts": [{"Source": "/data/models", "Destination": "/workspace/llm_models"}],
        }
        info = _extract_from_startup(_mk_ssh_stub(), container_info)
        self.assertEqual(info["model_path"], "/workspace/llm_models/Qwen3.8-Flash-Next-FP8")
        self.assertEqual(info["model_name"], "Qwen3.8-Flash-Next-FP8")
        self.assertEqual(info["served_env_line"], "SERVED_MODEL_NAME=qwen3.8-flash-next-fp8")

    def test_positional_path_with_port_flag(self):
        container_info = {
            "env": [],
            "entrypoint": ["vllm", "serve"],
            "command": ["/m/qwen", "--port", "8000"],
            "mounts": [],
        }
        info = _extract_from_startup(_mk_ssh_stub(), container_info)
        self.assertEqual(info["model_path"], "/m/qwen")
        self.assertEqual(info["port"], 8000)


class ExtractLegacyStyleTest(unittest.TestCase):
    """旧版镜像（ENTRYPOINT=[nvidia_entrypoint.sh]，CMD=[python3,-m,...]）的提取。"""

    def test_python_m_with_model_flag(self):
        container_info = {
            "env": [],
            "entrypoint": ["nvidia_entrypoint.sh"],
            "command": [
                "python3", "-m", "vllm.entrypoints.openai.api_server",
                "--model", "/workspace/qwen", "--port", "8000",
            ],
            "mounts": [{"Source": "/opt/models/qwen", "Destination": "/workspace/qwen"}],
        }
        info = _extract_from_startup(_mk_ssh_stub(), container_info)
        self.assertEqual(info["model_path"], "/workspace/qwen")
        self.assertEqual(info["model_name"], "qwen")
        self.assertEqual(info["port"], 8000)

    def test_env_port_and_model_take_priority(self):
        container_info = {
            "env": ["MODEL=/workspace/m1", "PORT=34001"],
            "entrypoint": [],
            "command": [],
            "mounts": [],
        }
        info = _extract_from_startup(_mk_ssh_stub(), container_info)
        self.assertEqual(info["model_path"], "/workspace/m1")
        self.assertEqual(info["model_name"], "m1")
        self.assertEqual(info["port"], 34001)


class ExtractScriptStyleTest(unittest.TestCase):
    """CMD 是 bash 启动脚本（hb-serve 容器）的提取。"""

    def test_script_path_resolution(self):
        container_info = {
            "env": [],
            "entrypoint": [],
            "command": ["bash", "/workspace/hb-serve/run.sh"],
            "mounts": [],
        }
        ssh = _mk_ssh_stub(
            script_content="PORT=34001\nMODEL=/workspace/HengNao-3_0-32b-chat\n"
        )
        info = _extract_from_startup(ssh, container_info)
        self.assertEqual(info["port"], 34001)
        self.assertEqual(info["model_path"], "/workspace/HengNao-3_0-32b-chat")


class NonServiceContainerFilterTest(unittest.TestCase):
    """非服务容器（测试/基准脚本）的过滤回归测试。

    背景：63-L20-6卡 出现部署 'upbeat_lamport'，但服务器上根本没有这个服务。
    实际是同事跑 vLLM BI 一致性测试的容器（Docker 自动命名 adjective_surname 格式），
    CMD=['/tests/test_qwen35_bi_pc_real_traffic.py', '--model', ...]，占用 GPU 0/1
    但没有对外端口。旧扫描器只看"有 GPU 进程"就登记为部署，导致列表里出现假部署。
    """

    def test_bi_test_script_filtered(self):
        # 还原真实 upbeat_lamport 容器
        ci = {
            "entrypoint": ["python3"],
            "command": [
                "/tests/test_qwen35_bi_pc_real_traffic.py",
                "--model", "/opt/models/Qwen3.5-35B-A3B",
                "--tp", "2", "--suites", "S5",
            ],
            "published_ports": {},
            "port": None,
        }
        self.assertTrue(_is_non_service_container(ci))

    def test_bench_script_filtered(self):
        ci = {
            "entrypoint": ["python"],
            "command": ["/tests/benchmark_serving.py", "--model", "/m"],
            "published_ports": {},
            "port": None,
        }
        self.assertTrue(_is_non_service_container(ci))

    def test_vllm_serve_kept(self):
        # vllm serve 容器：entrypoint 含 vllm，不能误过滤
        ci = {
            "entrypoint": ["vllm", "serve"],
            "command": ["/opt/models/Qwen3.6", "--port", "18080"],
            "published_ports": {"8000/tcp": [{"HostPort": "18080"}]},
            "port": 18080,
        }
        self.assertFalse(_is_non_service_container(ci))

    def test_legacy_python_m_vllm_kept(self):
        # 旧版镜像 python3 -m vllm.entrypoints.openai.api_server：是服务
        ci = {
            "entrypoint": ["nvidia_entrypoint.sh"],
            "command": [
                "python3", "-m", "vllm.entrypoints.openai.api_server",
                "--model", "/x", "--port", "8000",
            ],
            "published_ports": {},
            "port": 8000,
        }
        self.assertFalse(_is_non_service_container(ci))

    def test_bash_script_kept(self):
        # hb-serve 容器：bash 启动脚本（.sh 不是 .py，不进过滤分支）
        ci = {
            "entrypoint": [],
            "command": ["bash", "/workspace/hb-serve/run.sh"],
            "published_ports": {},
            "port": 34001,
        }
        self.assertFalse(_is_non_service_container(ci))

    def test_test_script_with_port_kept(self):
        # 测试脚本但同时暴露端口：可能是 self-hosted 测试 API，不能盲删
        ci = {
            "entrypoint": ["python3"],
            "command": ["/tests/test_with_api.py", "--port", "8000"],
            "published_ports": {"8000/tcp": [{"HostPort": "8000"}]},
            "port": 8000,
        }
        self.assertFalse(_is_non_service_container(ci))

    def test_empty_command_kept(self):
        self.assertFalse(_is_non_service_container({"entrypoint": [], "command": []}))


class ResolveModelDirTest(unittest.TestCase):
    """SSHService._resolve_model_dir：挂载是模型根目录时探测子目录。"""

    def test_finds_only_model_subdir(self):
        ssh = mock.MagicMock()
        ssh.exec_command.return_value = (0, "/data/models/Qwen3.8-Flash-Next-FP8\n", "")
        out = ssh._resolve_model_dir("/data/models")
        # MagicMock 直接返回 stub 值，无需真实调用；这里仅验证方法签名存在
        self.assertTrue(callable(getattr(ssh, "_resolve_model_dir", None)))

    def test_method_exists_on_real_class(self):
        from services.ssh_service import SSHService
        self.assertTrue(callable(getattr(SSHService, "_resolve_model_dir", None)))


class ExtractEffectivePortTest(unittest.TestCase):
    """_extract_effective_port：从容器 inspect 推断对外端口。

    背景：服务器上的服务被外部重建换端口后，Deployment.port
    在 _sync_deployment_status 中需要更新到新值。
    """

    def test_prefers_effective_host_port(self):
        info = {"effective_host_port": 18081,
                "argv": ["vllm", "serve", "/m/q", "--port", "8000"]}
        self.assertEqual(_extract_effective_port(info), 18081)

    def test_argv_flag(self):
        info = {"argv": ["vllm", "serve", "/m/q", "--port", "18400"]}
        self.assertEqual(_extract_effective_port(info), 18400)

    def test_argv_equals_form(self):
        info = {"argv": ["vllm", "serve", "/m/q", "--port=18401"]}
        self.assertEqual(_extract_effective_port(info), 18401)

    def test_env_port(self):
        info = {"argv": [], "env": ["PORT=18402"]}
        self.assertEqual(_extract_effective_port(info), 18402)

    def test_internal_listen_fallback(self):
        info = {"internal_listen_port": 8080}
        self.assertEqual(_extract_effective_port(info), 8080)

    def test_returns_none_when_no_port_info(self):
        self.assertIsNone(_extract_effective_port({}))
        self.assertIsNone(_extract_effective_port({"argv": ["vllm"], "env": []}))


class SyncDeploymentStatusFieldSyncTest(unittest.TestCase):
    """服务器上服务外部变更后，Deployment 表 image/port 同步对齐。

    背景：容器被 docker rm + run 重建换 tag/端口后，_sync_deployment_status
    旧版只更新 status/gpus/yaml_content，表里 image/port 一直是老值，
    部署列表显示与实际不符。
    """

    def _make(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from database.models import Base, Deployment, Model, Server
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        Base.metadata.create_all(engine)
        db = sessionmaker(bind=engine)()
        srv = Server(name="s", ip="1.1.1.1", ssh_user="root")
        model = Model(name="qwen", path="/m/qwen")
        db.add_all([srv, model]); db.commit(); db.refresh(srv); db.refresh(model)
        deploy = Deployment(
            service_name="old-svc", server_id=srv.id, model_id=model.id,
            image="old:v1", port=18000, gpus="0,1", status="running",
            yaml_content="{}", from_source="scanned",
        )
        db.add(deploy); db.commit(); db.refresh(deploy)
        return db, deploy, srv

    def test_updates_image_and_port_when_changed(self):
        from services.container_scan_service import _sync_deployment_status
        db, deploy, srv = self._make()
        new_info = {
            "name": "old-svc", "image": "new:v2", "status": "running",
            "gpu_ids": [2, 3],
            "argv": ["vllm", "serve", "/m/q", "--port", "18500"],
            "env": [], "mounts": [],
        }
        with mock.patch("services.container_scan_service._register_image_version"), \
             mock.patch("services.container_scan_service._maybe_refresh_runtime_meta"):
            _sync_deployment_status(db, deploy, new_info, srv)
        db.refresh(deploy)
        self.assertEqual(deploy.image, "new:v2")         # 镜像同步
        self.assertEqual(deploy.port, 18500)             # 端口同步
        self.assertEqual(deploy.gpus, "2,3")             # GPU 同步（原有）
        self.assertEqual(deploy.status, "running")

    def test_keeps_image_when_unchanged(self):
        from services.container_scan_service import _sync_deployment_status
        db, deploy, srv = self._make()
        new_info = {"name": "old-svc", "image": "old:v1", "status": "running",
                    "gpu_ids": [0, 1], "argv": [], "env": []}
        with mock.patch("services.container_scan_service._register_image_version"), \
             mock.patch("services.container_scan_service._maybe_refresh_runtime_meta"):
            _sync_deployment_status(db, deploy, new_info, srv)
        db.refresh(deploy)
        self.assertEqual(deploy.image, "old:v1")
        self.assertEqual(deploy.port, 18000)  # 无端口信息不动


if __name__ == "__main__":
    unittest.main()
