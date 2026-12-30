"""克隆部署功能单测：spec 解析、模型反查、GPU/端口挑选、payload 组装。"""
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, Model, ModelLocation, Server
from services.deployment_clone_service import (
    build_clone_payload,
    parse_clone_spec,
    pick_free_gpus,
    pick_free_port,
)


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _make_source_deploy(db, model_id: int, server_id: int = 1) -> Deployment:
    """构造一个模仿容器扫描产出的 Deployment（yaml_content 是 docker inspect 结果）。"""
    container_info = {
        "name": "vllm-m5",
        "image": "docker.das-security.cn/hb/vllm:v1",
        "gpu_ids": [0, 1],
        "argv": [
            "/opt/nvidia/nvidia_entrypoint.sh",
            "python3", "-m", "vllm.entrypoints.openai.api_server",
            "--model", "/home/zhaoyu/models/qwen36_35b/hf_step80",
            "--served-model-name", "m80_s42",
            "--tensor-parallel-size", "2",
            "--port", "18411",
            "--max-model-len", "262144",
            "--gpu-memory-utilization", "0.90",
        ],
        "env": ["PATH=/usr/bin", "MODEL=/home/zhaoyu/models/qwen36_35b/hf_step80", "PORT=18411"],
        "mounts": [{"Source": "/home/zhaoyu", "Destination": "/home/zhaoyu"}],
        "model_path": "/home/zhaoyu/models/qwen36_35b/hf_step80",
        "status": "running",
        "running": True,
    }
    d = Deployment(
        service_name="vllm-m5",
        server_id=server_id,
        model_id=model_id,
        image=container_info["image"],
        port=18411,
        gpus="0,1",
        status="running",
        yaml_content=json.dumps(container_info, ensure_ascii=False),
        from_source="scanned",
        service_type="chat",
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


class ParseCloneSpecTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80", gpu_required=2)
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)

    def test_extracts_basic_fields(self):
        spec = parse_clone_spec(self.deploy)
        self.assertEqual(spec["image"], "docker.das-security.cn/hb/vllm:v1")
        self.assertEqual(spec["port"], 18411)
        self.assertEqual(spec["tp_size"], 2)
        self.assertEqual(spec["gpu_count"], 2)
        self.assertEqual(spec["model_path"], "/home/zhaoyu/models/qwen36_35b/hf_step80")

    def test_extracts_vllm_flags(self):
        spec = parse_clone_spec(self.deploy)
        self.assertEqual(spec["vllm_flags"]["max_model_len"], "262144")
        self.assertEqual(spec["vllm_flags"]["gpu_memory_utilization"], "0.90")
        self.assertEqual(spec["vllm_flags"]["served_model_name"], "m80_s42")

    def test_filters_base_env(self):
        spec = parse_clone_spec(self.deploy)
        self.assertNotIn("PATH", spec["env"])

    def test_handles_workspace_path_via_mounts(self):
        """容器内 /workspace/<name> 路径通过 mounts 还原为宿主路径。"""
        container_info = json.loads(self.deploy.yaml_content)
        container_info["argv"] = [
            "python3", "--model", "/workspace/my-model", "--port", "8000",
        ]
        container_info["mounts"] = [
            {"Source": "/data/models/my-model", "Destination": "/workspace/my-model"},
        ]
        self.deploy.yaml_content = json.dumps(container_info, ensure_ascii=False)
        self.db.commit()
        spec = parse_clone_spec(self.deploy)
        self.assertEqual(spec["model_path"], "/data/models/my-model")

    def test_handles_empty_yaml(self):
        self.deploy.yaml_content = ""
        self.db.commit()
        spec = parse_clone_spec(self.deploy)
        self.assertEqual(spec["port"], 18411)  # 退化为 source.port
        self.assertEqual(spec["gpu_count"], 1)


class BuildClonePayloadTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80", gpu_required=2)
        self.db.add(self.model)
        self.src_server = Server(name="src", ip="1.1.1.1", ssh_user="root")
        self.tgt_server = Server(name="tgt", ip="2.2.2.2", ssh_user="root")
        self.db.add_all([self.src_server, self.tgt_server])
        self.db.commit()
        for s in (self.src_server, self.tgt_server):
            self.db.refresh(s)
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id, self.src_server.id)

    def test_payload_with_explicit_gpus_and_port(self):
        # mock SSH 调用（port pick 不应触发——用户已显式给）
        payload = build_clone_payload(
            self.db, self.deploy, self.tgt_server, gpus="4,5", port=29000,
        )
        self.assertEqual(payload["service_name"], "vllm-m5-clone")
        self.assertEqual(payload["server_id"], self.tgt_server.id)
        self.assertEqual(payload["model_id"], self.model.id)
        self.assertEqual(payload["gpus"], "4,5")
        self.assertEqual(payload["port"], 29000)
        # extra_env 中 tp_size 按 GPU 数重算
        self.assertEqual(payload["extra_env"].get("TENSOR_PARALLEL_SIZE"), "2")
        self.assertTrue(payload["_target_model_missing"])

    def test_service_name_collision_appends_suffix(self):
        # 预占一个同名部署
        self.db.add(Deployment(
            service_name="vllm-m5-clone", server_id=self.tgt_server.id,
            model_id=self.model.id, image="x", port=1, gpus="0", status="running",
        ))
        self.db.commit()
        payload = build_clone_payload(self.db, self.deploy, self.tgt_server, gpus="4,5", port=29000)
        self.assertEqual(payload["service_name"], "vllm-m5-clone1")

    def test_clone_of_clone_strips_suffix_chain(self):
        # 源名已含 -clone / -clone2 后缀：克隆应剥离后缀再追加，不产生 clone-clone 链
        for source_name, expected in [
            ("vllm-m5-clone", "vllm-m5-clone"),  # 剥离后仍是 vllm-m5，加后缀回 vllm-m5-clone
            ("vllm-m5-clone3", "vllm-m5-clone"),
            ("vllm-m5", "vllm-m5-clone"),
        ]:
            self.deploy.service_name = source_name
            self.db.commit()
            payload = build_clone_payload(self.db, self.deploy, self.tgt_server, gpus="4,5", port=29000)
            self.assertEqual(payload["service_name"], expected, f"source={source_name}")

    def test_clone_of_clone_with_occupied_name_numbered(self):
        # 源名 -clone 剥离后追加仍撞名（目标已有 vllm-m5-clone）→ 数字后缀递增
        self.deploy.service_name = "vllm-m5-clone2"
        self.db.add(Deployment(
            service_name="vllm-m5-clone", server_id=self.tgt_server.id,
            model_id=self.model.id, image="x", port=1, gpus="0", status="running",
        ))
        self.db.commit()
        payload = build_clone_payload(self.db, self.deploy, self.tgt_server, gpus="4,5", port=29000)
        self.assertEqual(payload["service_name"], "vllm-m5-clone1")

    def test_uses_template_from_source(self):
        self.deploy.template_name = "vllm-chat"
        self.db.commit()
        payload = build_clone_payload(self.db, self.deploy, self.tgt_server, gpus="4,5", port=29000)
        self.assertEqual(payload["template_name"], "vllm-chat")

    def test_clone_payload_keeps_api_key_and_protocol(self):
        self.deploy.api_key = "secret-key"
        self.deploy.protocol = "https"
        self.db.commit()
        payload = build_clone_payload(self.db, self.deploy, self.tgt_server, gpus="4,5", port=29000)
        self.assertEqual(payload["api_key"], "secret-key")
        self.assertEqual(payload["protocol"], "https")


class DegradedContentCloneTest(unittest.TestCase):
    """yaml_content 为空/降级（新建未扫描、历史数据）时克隆不应失败。

    背景：Deployment.model_id 是外键必然可信；此前克隆只走 spec.model_path
    反查模型，空内容解析不出路径 → 直接 400「模型找不到」。同时 spec.gpu_count
    兜底为 1，多卡部署被错挑 1 张卡。
    """

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80", gpu_required=4)
        self.db.add(self.model)
        self.src_server = Server(name="src", ip="1.1.1.1", ssh_user="root")
        self.tgt_server = Server(name="tgt", ip="2.2.2.2", ssh_user="root")
        self.db.add_all([self.src_server, self.tgt_server])
        self.db.commit()
        for s in (self.src_server, self.tgt_server):
            self.db.refresh(s)
        self.db.refresh(self.model)

    def _make_degraded_deploy(self, yaml_content: str) -> Deployment:
        d = Deployment(
            service_name="degraded-deploy",
            server_id=self.src_server.id,
            model_id=self.model.id,
            image="vllm/vllm-openai:v0.20.2",
            port=34001,
            gpus="0,1,2,3",
            status="running",
            yaml_content=yaml_content,
            from_source="manual",
        )
        self.db.add(d)
        self.db.commit()
        self.db.refresh(d)
        return d

    def test_empty_yaml_falls_back_to_model_id(self):
        d = self._make_degraded_deploy("")
        with mock.patch("services.deployment_clone_service.pick_free_gpus", return_value=[4, 5, 6, 7]) as pf, \
             mock.patch("services.deployment_clone_service.pick_free_port", return_value=34002):
            payload = build_clone_payload(self.db, d, self.tgt_server)
        self.assertEqual(payload["model_id"], self.model.id)
        # 多卡部署降级时按行上 gpus 数挑卡，不是兜底的 1 张
        self.assertEqual(pf.call_args[0][1], 4)
        self.assertEqual(payload["gpus"], "4,5,6,7")

    def test_unparseable_yaml_falls_back_to_model_id(self):
        d = self._make_degraded_deploy("not-json-at-all")
        with mock.patch("services.deployment_clone_service.pick_free_gpus", return_value=[4]) as pf, \
             mock.patch("services.deployment_clone_service.pick_free_port", return_value=34002):
            payload = build_clone_payload(self.db, d, self.tgt_server)
        self.assertEqual(payload["model_id"], self.model.id)
        self.assertEqual(payload["image"], "vllm/vllm-openai:v0.20.2")

    def test_single_gpu_degraded_not_inflated(self):
        d = self._make_degraded_deploy("")
        d.gpus = "3"
        self.db.commit()
        with mock.patch("services.deployment_clone_service.pick_free_gpus", return_value=[6]) as pf, \
             mock.patch("services.deployment_clone_service.pick_free_port", return_value=34006):
            payload = build_clone_payload(self.db, d, self.tgt_server)
        self.assertEqual(pf.call_args[0][1], 1)

    def test_full_content_still_uses_gpu_ids(self):
        """正常内容（容器扫描过）走 gpu_ids，不受兜底逻辑影响。"""
        info = {
            "image": "vllm/vllm-openai:v0.20.2",
            "gpu_ids": ["0", "1"],
            "argv": ["/workspace/model", "--tensor-parallel-size", "2"],
            "entrypoint": ["vllm", "serve"],
            "command": ["/workspace/model", "--tensor-parallel-size", "2"],
            "env": [],
            "mounts": [],
        }
        d = Deployment(
            service_name="full-deploy",
            server_id=self.src_server.id,
            model_id=self.model.id,
            image=info["image"],
            port=34001,
            gpus="0,1",
            status="running",
            yaml_content=json.dumps(info),
        )
        self.db.add(d)
        self.db.commit()
        self.db.refresh(d)
        with mock.patch("services.deployment_clone_service.pick_free_gpus", return_value=[4, 5]) as pf, \
             mock.patch("services.deployment_clone_service.pick_free_port", return_value=34002):
            payload = build_clone_payload(self.db, d, self.tgt_server)
        self.assertEqual(pf.call_args[0][1], 2)


class PickFreeGpusTest(unittest.TestCase):
    def _ssh_stub(self, free_count, total=8):
        lines = []
        for i in range(total):
            used = "0" if i < free_count else "70000"
            lines.append(f"{i}, {used} MiB")
        return SimpleNamespace(
            exec_command=lambda cmd, timeout=60: (0, "\n".join(lines) + "\n", ""),
            close=lambda: None,
        )

    @mock.patch("services.deployment_clone_service.SSHService")
    def test_picks_first_n_free(self, mock_cls):
        mock_cls.return_value = self._ssh_stub(free_count=4)
        server = SimpleNamespace(name="s", ip="1.1.1.1", ssh_user="root", ssh_key=None, ssh_port=22)
        got = pick_free_gpus(server, count=2)
        self.assertEqual(got, [0, 1])

    @mock.patch("services.deployment_clone_service.SSHService")
    def test_raises_when_insufficient(self, mock_cls):
        mock_cls.return_value = self._ssh_stub(free_count=1)
        server = SimpleNamespace(name="s", ip="1.1.1.1", ssh_user="root", ssh_key=None, ssh_port=22)
        with self.assertRaises(RuntimeError):
            pick_free_gpus(server, count=2)


class VllmEntrypointSplitTest(unittest.TestCase):
    """parse_clone_spec 区分 entrypoint vs command 的回归测试。

    背景：vllm/vllm-openai v0.28.0 等新版镜像 ENTRYPOINT=["vllm","serve"]，
    旧实现把 entrypoint+command 拼起来解析导致把 "vllm serve" 当 vLLM 标志读，
    再渲染到模板 command 又叠一层 python3 -m 写法，最终容器报
    `vllm: error: unrecognized arguments: python3 -m vllm.entrypoints.openai.api_server`。
    """

    def _run(self, info: dict) -> dict:
        src = SimpleNamespace(
            yaml_content=json.dumps(info), image=info.get("image") or "",
            port=info.get("_port"), template_name="vllm-chat", service_type="chat",
        )
        return parse_clone_spec(src)

    def test_new_image_vllm_serve_entrypoint(self):
        """新版镜像：ENTRYPOINT=['vllm','serve']，CMD 才是真正的 vLLM 参数。"""
        info = {
            "image": "vllm/vllm-openai:v0.28.0",
            "entrypoint": ["vllm", "serve"],
            "command": ["/opt/models/qwen", "--tensor-parallel-size", "2", "--port", "18080"],
            "argv": ["vllm", "serve", "/opt/models/qwen", "--tensor-parallel-size", "2", "--port", "18080"],
            "env": [], "mounts": [], "gpu_ids": [0, 1], "_port": 18080,
        }
        spec = self._run(info)
        self.assertTrue(spec["is_vllm_serve_style"])
        # command 不应再包含 "vllm"/"serve" entrypoint token
        self.assertNotIn("vllm", spec["vllm_command"])
        self.assertNotIn("serve", spec["vllm_command"])
        self.assertEqual(spec["model_path"], "/opt/models/qwen")
        self.assertEqual(spec["tp_size"], 2)

    def test_legacy_image_python_m_entrypoint(self):
        """旧版镜像：ENTRYPOINT=['nvidia_entrypoint.sh']，CMD 是 python3 -m ... 写法。"""
        info = {
            "image": "vllm/vllm-openai:v0.6.3",
            "entrypoint": ["nvidia_entrypoint.sh"],
            "command": ["python3", "-m", "vllm.entrypoints.openai.api_server",
                        "--model", "/workspace/qwen", "--port", "8000"],
            "argv": ["python3", "-m", "vllm.entrypoints.openai.api_server",
                     "--model", "/workspace/qwen", "--port", "8000"],
            "env": [], "mounts": [], "gpu_ids": [0], "_port": 8000,
        }
        spec = self._run(info)
        self.assertFalse(spec["is_vllm_serve_style"])
        self.assertEqual(spec["vllm_command"][0], "python3")
        self.assertEqual(spec["model_path"], "/workspace/qwen")

    def test_no_explicit_command_only_argv(self):
        """旧 yaml_content 没有 entrypoint/command 字段，只有拼接 argv 的兜底场景。"""
        info = {
            "image": "vllm/vllm-openai:v0.28.0",
            "argv": ["vllm", "serve", "/m/qwen", "--port", "8000"],
            "env": [], "mounts": [], "gpu_ids": [0], "_port": 8000,
        }
        spec = self._run(info)
        self.assertTrue(spec["is_vllm_serve_style"])
        # 兜底分支应剥掉 "vllm serve" 前缀
        self.assertEqual(spec["vllm_command"][0], "/m/qwen")


class PickFreePortTest(unittest.TestCase):
    @mock.patch("services.deployment_clone_service.SSHService")
    def test_reuses_preferred_when_free(self, mock_cls):
        # 一次 ss -tln 输出 8000 不在监听列表 → 直接复用
        mock_cls.return_value = SimpleNamespace(
            exec_command=lambda cmd, timeout=60: (0, "LISTEN 0.0.0.0:9000\n", ""),
            close=lambda: None,
        )
        server = SimpleNamespace(name="s", ip="1.1.1.1", ssh_user="root", ssh_key=None, ssh_port=22)
        self.assertEqual(pick_free_port(server, prefer=8000), 8000)

    @mock.patch("services.deployment_clone_service.SSHService")
    def test_increments_when_busy(self, mock_cls):
        # ss -tln 显示 8000 在监听、8001 空闲 → 挑 8001
        mock_cls.return_value = SimpleNamespace(
            exec_command=lambda cmd, timeout=60: (
                0, "LISTEN 0.0.0.0:8000\nLISTEN [::]:8000\n", ""
            ),
            close=lambda: None,
        )
        server = SimpleNamespace(name="s", ip="1.1.1.1", ssh_user="root", ssh_key=None, ssh_port=22)
        self.assertEqual(pick_free_port(server, prefer=8000), 8001)

    @mock.patch("services.deployment_clone_service.SSHService")
    def test_falls_back_when_no_ss(self, mock_cls):
        # ss 不存在（exit 127）→ 回退源端口不校验，而不是把所有端口误判空闲
        mock_cls.return_value = SimpleNamespace(
            exec_command=lambda cmd, timeout=60: (127, "", "command not found"),
            close=lambda: None,
        )
        server = SimpleNamespace(name="s", ip="1.1.1.1", ssh_user="root", ssh_key=None, ssh_port=22)
        self.assertEqual(pick_free_port(server, prefer=8000), 8000)


class ExtraVolumesAndEnvTest(unittest.TestCase):
    """parse_clone_spec 透传源部署额外挂载/额外环境变量的回归测试。

    背景：vllm-bi 这类带 vLLM 源码 overlay（十几个 :ro 单文件挂载）和
    VLLM_BATCH_INVARIANT 等关键环境变量的部署，克隆/方案部署时这些项丢失
    导致新容器行为与源不一致。spec 必须把非模型/非系统挂载原样保留，
    并把非常规 env（排除模板自渲染的 PORT/MODEL/TP 等）一起透传。
    """

    def _run(self, info: dict) -> dict:
        src = SimpleNamespace(
            yaml_content=json.dumps(info), image=info.get("image") or "",
            port=info.get("_port"), template_name="vllm-chat", service_type="chat",
        )
        return parse_clone_spec(src)

    def test_extracts_overlay_mounts_and_biz_env(self):
        """vllm-bi 场景：12 条 vLLM 源码 overlay :ro 挂载 + BI 专用环境变量。"""
        info = {
            "image": "vllm/vllm-openai:v0.28.0",
            "entrypoint": ["vllm", "serve"],
            "argv": ["vllm", "serve", "/opt/models/qwen", "--port", "18000"],
            "env": [
                "PATH=/usr/bin",
                "VLLM_BATCH_INVARIANT=1",
                "VLLM_NO_USAGE_STATS=1",
                "PYTHONDONTWRITEBYTECODE=1",
                # 模板自渲染项：不应透传（否则可能跟模板默认值冲突）
                "MODEL=/opt/models/qwen",
                "PORT=18000",
                "TENSOR_PARALLEL_SIZE=2",
            ],
            "mounts": [
                # 模型挂载：应被剔除（模板用 model_path 单独渲染）
                {"Source": "/opt/models/qwen", "Destination": "/opt/models/qwen", "Mode": "ro"},
                # vLLM 源码 overlay：必须原样保留（含 :ro）
                {"Source": "/home/vllm_BI/overlay/v1/core/sched/scheduler.py",
                 "Destination": "/usr/local/lib/python3.12/dist-packages/vllm/v1/core/sched/scheduler.py",
                 "Mode": "ro"},
                {"Source": "/home/vllm_BI/overlay/model_executor/layers/linear.py",
                 "Destination": "/usr/local/lib/python3.12/dist-packages/vllm/model_executor/layers/linear.py",
                 "Mode": "ro"},
                # 系统挂载：剔除
                {"Source": "/etc/localtime", "Destination": "/etc/localtime", "Mode": "ro"},
                # key 目录：模板 key_path 单独处理，剔除
                {"Source": "/tmp/", "Destination": "/opt/runtime_data", "Mode": ""},
            ],
            "gpu_ids": [0, 1], "_port": 18000,
        }
        spec = self._run(info)

        # 额外挂载：只剩 2 条 overlay，含 :ro
        self.assertEqual(len(spec["extra_volumes"]), 2)
        for v in spec["extra_volumes"]:
            self.assertTrue(v.startswith("/home/vllm_BI/overlay/"))
            self.assertTrue(v.endswith(":ro"))

        # 关键 BI 环境变量被透传
        self.assertEqual(spec["env"].get("VLLM_BATCH_INVARIANT"), "1")
        self.assertEqual(spec["env"].get("VLLM_NO_USAGE_STATS"), "1")
        self.assertEqual(spec["env"].get("PYTHONDONTWRITEBYTECODE"), "1")
        # 模板自渲染项不透传（避免源里过期值跟模板默认叠加）
        self.assertNotIn("MODEL", spec["env"])
        self.assertNotIn("PORT", spec["env"])
        self.assertNotIn("TENSOR_PARALLEL_SIZE", spec["env"])
        # CUDA 噪声剔除
        self.assertNotIn("PATH", spec["env"])

    def test_no_extra_mounts_returns_empty(self):
        """纯模型部署（普通新建场景）：无额外挂载应返回空列表。"""
        info = {
            "image": "vllm/vllm-openai:v0.28.0",
            "argv": ["vllm", "serve", "/m/qwen", "--port", "8000"],
            "env": [], "mounts": [], "gpu_ids": [0], "_port": 8000,
        }
        spec = self._run(info)
        self.assertEqual(spec["extra_volumes"], [])
        self.assertEqual(spec["env"], {})

    def test_keeps_parent_model_mount(self):
        """源容器把模型父目录挂到 /workspace/models 时，这条挂载必须留下。"""
        info = {
            "image": "vllm/vllm-openai:v0.20.2",
            "entrypoint": ["vllm", "serve"],
            "command": ["--model", "/workspace/models/Qwen3.6-35B-A3B", "--port", "34001"],
            "argv": ["vllm", "serve", "--model", "/workspace/models/Qwen3.6-35B-A3B", "--port", "34001"],
            "env": [],
            "mounts": [
                {"Source": "/data/models", "Destination": "/workspace/models", "Mode": ""},
                {"Source": "/opt/models/chat_template.jinja", "Destination": "/chat_template.jinja", "Mode": "ro"},
            ],
            "gpu_ids": [6, 7],
            "_port": 35004,
        }
        spec = self._run(info)
        self.assertIn("/data/models:/workspace/models", spec["extra_volumes"])
        self.assertIn("/opt/models/chat_template.jinja:/chat_template.jinja:ro", spec["extra_volumes"])


if __name__ == "__main__":
    unittest.main()
