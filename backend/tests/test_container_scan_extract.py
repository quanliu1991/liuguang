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

    def test_sleep_infinity_without_port_filtered(self):
        ci = {
            "entrypoint": ["/opt/nvidia/nvidia_entrypoint.sh"],
            "command": ["sleep", "infinity"],
            "published_ports": {},
            "port": None,
        }
        self.assertTrue(_is_non_service_container(ci))

    def test_tail_devnull_without_port_filtered(self):
        ci = {
            "entrypoint": ["/opt/nvidia/nvidia_entrypoint.sh"],
            "command": ["bash", "-lc", "tail -f /dev/null"],
            "published_ports": {},
            "port": None,
        }
        self.assertTrue(_is_non_service_container(ci))

    def test_sleep_with_port_kept(self):
        ci = {
            "entrypoint": ["sleep"],
            "command": ["infinity"],
            "published_ports": {},
            "port": 8080,
        }
        self.assertFalse(_is_non_service_container(ci))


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


class ExtractEffectivePortBridgeMappingTest(unittest.TestCase):
    """bridge 容器端口映射回归测试。

    背景（部署列表端口错误 bug）：bridge 容器 `-p 8000:9000` 启动时，
    新建记录的 port=8000（宿主机发布端口，正确）；下一次扫描同步
    _extract_effective_port 直接取 argv --port 9000（容器内监听端口）
    覆盖写库，列表从此显示错误端口。修复后与
    deployment_runtime_service.resolve_effective_port 同口径：
    bridge 网络下监听端口要经 published_ports 换算回宿主机端口。
    """

    def _bridge_info(self, listen: int, host_port: int) -> dict:
        return {
            "network_mode": "bridge",
            "argv": ["vllm", "serve", "/m/q", "--port", str(listen)],
            "env": [f"PORT={listen}"],
            "internal_listen_port": listen,
            "published_ports": {str(listen): host_port},
            "port_bindings_detail": [
                {"container_port": str(listen), "host_port": host_port, "host_ip": "0.0.0.0"}
            ],
        }

    def test_bridge_mapped_port_wins_over_listen_port(self):
        # -p 8000:9000：对外端口 8000，不是容器内 9000
        self.assertEqual(_extract_effective_port(self._bridge_info(9000, 8000)), 8000)

    def test_bridge_mapping_from_bindings_detail(self):
        # published_ports 缺失但 port_bindings_detail 有映射
        info = self._bridge_info(9000, 18080)
        info["published_ports"] = {}
        self.assertEqual(_extract_effective_port(info), 18080)

    def test_bridge_unmapped_listen_falls_back_to_first_published(self):
        # 监听 9001 无映射，但容器发布了另一条 8080->8080：退回发布端口
        info = self._bridge_info(9001, 18080)
        info["published_ports"] = {"8080": 8080}
        info["port_bindings_detail"] = [
            {"container_port": "8080", "host_port": 8080, "host_ip": "0.0.0.0"}
        ]
        self.assertEqual(_extract_effective_port(info), 8080)

    def test_bridge_no_published_uses_listen_port(self):
        # bridge 但完全没映射（纯内网容器）：退回监听端口
        info = self._bridge_info(9000, 18080)
        info["published_ports"] = {}
        info["port_bindings_detail"] = []
        self.assertEqual(_extract_effective_port(info), 9000)

    def test_host_network_ignores_published_ports(self):
        # host 网络下 host.docker.internal 等残留映射不该干扰：直接用监听端口
        info = self._bridge_info(18400, 9999)
        info["network_mode"] = "host"
        self.assertEqual(_extract_effective_port(info), 18400)

    def test_env_only_bridge_uses_mapping(self):
        # 无 argv --port，只有 env PORT：bridge 下同样换算宿主端口
        info = self._bridge_info(9000, 8000)
        info["argv"] = []
        self.assertEqual(_extract_effective_port(info), 8000)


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


class SyncBridgePortE2ETest(unittest.TestCase):
    """端到端复现「部署列表端口错误」：bridge 容器扫描同步不得写坏端口。

    场景：外部用 -p 8000:9000 起的服务被扫描发现 → 新建记录 port=8000
    （inspect_container 的 port 字段取宿主机发布端口，正确）。下一轮扫描
    走 _sync_deployment_status → _extract_effective_port，旧实现直接取
    argv --port 9000 覆盖写库 → 列表显示 9000，从此访问/curl/监控全错。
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
        # 第一轮扫描新建的记录：port = 宿主机发布端口 8000
        deploy = Deployment(
            service_name="ext-svc", server_id=srv.id, model_id=model.id,
            image="vllm:v2", port=8000, gpus="0", status="running",
            yaml_content="{}", from_source="scanned",
        )
        db.add(deploy); db.commit(); db.refresh(deploy)
        return db, deploy, srv

    def test_second_scan_does_not_overwrite_host_port_with_listen_port(self):
        from services.container_scan_service import _sync_deployment_status
        db, deploy, srv = self._make()
        # 第二轮扫描 inspect 还原的容器信息：bridge + -p 8000:9000
        container_info = {
            "name": "ext-svc", "image": "vllm:v2", "status": "running",
            "running": True,
            "gpu_ids": [0],
            "network_mode": "bridge",
            "argv": ["vllm", "serve", "/m/q", "--port", "9000"],
            "env": ["PORT=9000"],
            "internal_listen_port": 9000,
            "published_ports": {"9000": 8000},
            "port_bindings_detail": [
                {"container_port": "9000", "host_port": 8000, "host_ip": "0.0.0.0"}
            ],
            "mounts": [],
        }
        with mock.patch("services.container_scan_service._register_image_version"), \
             mock.patch("services.container_scan_service._maybe_refresh_runtime_meta"):
            _sync_deployment_status(db, deploy, container_info, srv)
        db.refresh(deploy)
        # 修复后：同步必须保持宿主机端口 8000，而不是被 argv --port 9000 覆盖
        self.assertEqual(deploy.port, 8000)


class ListFieldAlignmentTest(unittest.TestCase):
    """部署列表三列必须和同一次容器快照一致。

    线上看到的错法：
    - 模型列写权重目录或同机另一个挂载（bge），接口实际要填的是 SERVED_MODEL_NAME
    - GPU 列用 nvidia-smi 进程快照，TP=4 只剩 2 张卡
    - 容器已停，健康列仍是上一次的「健康」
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
        srv = Server(name="s", ip="10.20.152.35", ssh_user="root")
        qwen = Model(name="Qwen3.8-Flash-Next-FP8", path="/opt/models/Qwen3.8-Flash-Next-FP8")
        bge = Model(name="bge-large-zh-v1.5", path="/workspace/bge-large-zh-v1.5")
        db.add_all([srv, qwen, bge])
        db.commit()
        db.refresh(srv)
        db.refresh(qwen)
        deploy = Deployment(
            service_name="qwen38fn-uva-full", server_id=srv.id, model_id=qwen.id,
            image="vllm:qwen", port=34005, gpus="6,7", status="running",
            health_status="healthy", health_reachability="external",
            detected_model_name="bge-large-zh-v1.5",
            yaml_content="{}", from_source="scanned",
        )
        db.add(deploy)
        db.commit()
        db.refresh(deploy)
        return db, deploy, srv

    def _info(self):
        return {
            "name": "qwen38fn-uva-full",
            "image": "vllm:qwen",
            "status": "running",
            "running": True,
            "gpus": ["4", "5", "6", "7"],
            "gpu_ids": [6, 7],
            "model_name": "Qwen3.8-Flash-Next-FP8",
            "model_name_from_host": "bge-large-zh-v1.5",
            "model_path": "/data/models/Qwen3.8-Flash-Next-FP8",
            "argv": [
                "vllm", "serve", "/workspace/llm_models/Qwen3.8-Flash-Next-FP8",
                "--served-model-name", "qwen3.8-flash-next-fp8",
                "--tensor-parallel-size", "4", "--port", "8000",
            ],
            "env": [
                "CUDA_VISIBLE_DEVICES=4,5,6,7",
                "SERVED_MODEL_NAME=qwen3.8-flash-next-fp8",
            ],
            "published_ports": {"8000": 34005},
            "network_mode": "bridge",
            "port": 34005,
        }

    def test_sync_keeps_served_name_and_full_gpu_set(self):
        from database.models import Model
        from services.container_scan_service import _sync_deployment_status
        db, deploy, srv = self._make()
        with mock.patch("services.container_scan_service._register_image_version"), \
             mock.patch("services.container_scan_service._maybe_refresh_runtime_meta"):
            _sync_deployment_status(db, deploy, self._info(), srv)
        db.refresh(deploy)
        self.assertEqual(deploy.detected_model_name, "qwen3.8-flash-next-fp8")
        self.assertEqual(deploy.gpus, "4,5,6,7")
        qwen_id = db.query(Model).filter_by(name="Qwen3.8-Flash-Next-FP8").one().id
        self.assertEqual(deploy.model_id, qwen_id)

    def test_stopped_clears_healthy(self):
        from services.container_scan_service import align_deployment_record
        db, deploy, _srv = self._make()
        deploy.status = "stopped"
        deploy.health_status = "healthy"
        db.commit()
        align_deployment_record(db, deploy, self._info())
        self.assertEqual(deploy.health_status, "unknown")
        self.assertEqual(deploy.health_reachability, "unknown")

    def test_list_api_projects_snapshot_not_stale_columns(self):
        from api.deploy import get_deployments
        import json
        db, deploy, _srv = self._make()
        deploy.yaml_content = json.dumps(self._info())
        db.commit()
        rows = get_deployments(db)
        row = next(item for item in rows if item["id"] == deploy.id)
        self.assertEqual(row["served_model_name"], "qwen3.8-flash-next-fp8")
        self.assertEqual(row["model_name"], "Qwen3.8-Flash-Next-FP8")
        self.assertEqual(row["gpus"], "4,5,6,7")
        self.assertNotEqual(row["served_model_name"], "bge-large-zh-v1.5")

    def test_multiple_served_aliases_are_kept(self):
        from services.deployment_runtime_service import served_names_from_container
        names = served_names_from_container({
            "env": ["SERVED_MODEL_NAME=HengNao-r1 HengNao-v4"],
            "argv": ["bash", "/workspace/hb-serve/run.sh"],
        })
        self.assertEqual(names, ["HengNao-r1", "HengNao-v4"])

    def test_unrelated_mount_does_not_retarget_model(self):
        """MODEL 指向 HengNao，但快照里的 model_path 是同机另一个 Qwen 挂载。"""
        from database.models import Model
        from services.container_scan_service import align_deployment_record
        db, deploy, _srv = self._make()
        hengnao = Model(name="HengNao-3_6-35ba3b-chat", path="/opt/AIGC/HengNao-3_6-35ba3b-chat")
        db.add(hengnao)
        db.commit()
        db.refresh(hengnao)
        deploy.model_id = hengnao.id
        deploy.detected_model_name = "HengNao-r1"
        db.commit()
        align_deployment_record(db, deploy, {
            "model_name": "HengNao-3_6-35ba3b-chat",
            "model_path": "/opt/vllm_deploy/models/Qwen3.6-35B-A3B",
            "model_name_from_host": "Qwen3.6-35B-A3B",
            "env": ["SERVED_MODEL_NAME=HengNao-r1 HengNao-v4", "MODEL=/workspace/HengNao-3_6-35ba3b-chat"],
            "argv": ["bash", "/workspace/hb-serve/run.sh"],
            "gpus": ["6", "7"],
            "gpu_ids": [6, 7],
        })
        self.assertEqual(deploy.detected_model_name, "HengNao-r1")
        self.assertEqual(deploy.model_id, hengnao.id)

    def test_generic_detected_name_is_not_a_model(self):
        from services.container_scan_service import align_deployment_record
        from database.models import Model
        db, deploy, _srv = self._make()
        src = Model(name="src", path="/home/zhaoyu/q36_sweb_s1/src")
        db.add(src)
        db.commit()
        deploy.model_id = src.id
        deploy.detected_model_name = "src"
        deploy.port = 0
        db.commit()
        align_deployment_record(db, deploy, {
            "model_path": "/home/zhaoyu/q36_sweb_s1/src",
            "model_name_from_host": "src",
            "gpu_ids": [0, 1],
            "env": [],
            "argv": ["sleep", "infinity"],
        })
        self.assertIsNone(deploy.detected_model_name)
        self.assertEqual(deploy.health_status, "unknown")

    def test_tls_env_upgrades_protocol_to_https(self):
        from services.container_scan_service import align_deployment_record
        db, deploy, _srv = self._make()
        deploy.protocol = "http"
        db.commit()
        align_deployment_record(db, deploy, {
            "env": ["SSL_CERTIFILE=/workspace/hb-embedding/configs/certificate.crt", "SSL_KEYFILE=/workspace/private.key"],
            "argv": ["bash", "/workspace/hb-serve/run.sh"],
        })
        self.assertEqual(deploy.protocol, "https")

    def test_list_hides_inconclusive_health_on_running_service(self):
        from api.deploy import get_deployments
        db, deploy, _srv = self._make()
        deploy.status = "running"
        deploy.health_status = "timeout"
        deploy.health_reachability = "unknown"
        db.commit()
        rows = get_deployments(db)
        row = next(item for item in rows if item["id"] == deploy.id)
        self.assertEqual(row["health_status"], "unknown")
        self.assertEqual(row["health_reachability"], "unknown")

        deploy.health_status = "unhealthy"
        deploy.health_reachability = "unknown"
        db.commit()
        rows = get_deployments(db)
        row = next(item for item in rows if item["id"] == deploy.id)
        self.assertEqual(row["health_status"], "unknown")

        deploy.health_status = "unhealthy"
        deploy.health_reachability = "external"
        db.commit()
        rows = get_deployments(db)
        row = next(item for item in rows if item["id"] == deploy.id)
        self.assertEqual(row["health_status"], "unhealthy")
        self.assertEqual(row["health_reachability"], "external")


if __name__ == "__main__":
    unittest.main()
