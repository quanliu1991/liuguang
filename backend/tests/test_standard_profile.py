"""StandardProfile 标准方案测试：derive / resolve 优先级 / recommend / sediment / 锁定。

覆盖：
- derive：机型显存未知 / weight 缺失时 cards 无法推导并说明原因
- resolve：锁定 > 沉淀 > 推导；纯推导 verified=False
- recommend_default：锁定优先 → 成功次数 → 最近成功；无档案引导
- sediment：成功部署回写 upsert 不重复；锁定档案参数不变但计数增加
- image_key 归一化：带/不带 SWR 前缀视为同一镜像
- 智能体 prepare_deployment：默认取标准方案、显式覆盖标注 deviations
- build_deploy_command_preview：docker run 命令生成 + 挂载文件存在性检查
"""
import json
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Model, Server, Deployment, StandardProfile
from services.deploy_service import image_ref_key
from services.standard_profile_service import (
    derive_profile,
    resolve_for_deploy,
    recommend_default,
    sediment_from_success,
    find_profile,
    set_locked,
    list_profiles,
    gpu_type_of,
    build_deploy_command_preview,
)


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _make_server(db, gpu_name="NVIDIA A800-SXM4-80GB", gpu_mem_mi=81920):
    server = Server(
        name="srv-a800",
        ip="10.0.0.1",
        ssh_user="root",
        gpu_count=8,
        gpu_name=gpu_name,
        gpu_memory_mi=gpu_mem_mi,
    )
    db.add(server)
    db.commit()
    db.refresh(server)
    return server


def _make_model(db, name="Qwen3-32B", weight_bytes=65_000_000_000):
    model = Model(name=name, gpu_required=2, weight_bytes=weight_bytes)
    db.add(model)
    db.commit()
    db.refresh(model)
    return model


def _make_deployment(db, server, model, image, port=34001, gpus="0,1", name="test-svc"):
    deploy = Deployment(
        service_name=name,
        server_id=server.id,
        model_id=model.id,
        image=image,
        port=port,
        gpus=gpus,
        status="running",
    )
    db.add(deploy)
    db.commit()
    db.refresh(deploy)
    return deploy


SWR = "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/vllm/vllm-openai:v0.20.2"
BARE = "vllm/vllm-openai:v0.20.2"


class TestImageRefKeyNormalization(unittest.TestCase):
    def test_swr_prefix_and_bare_ref_are_same_key(self):
        self.assertEqual(image_ref_key(SWR), image_ref_key(BARE))


class TestGpuTypeOf(unittest.TestCase):
    def test_normalizes_long_gpu_name(self):
        server = Server(gpu_name="NVIDIA A800-SXM4-80GB")
        self.assertEqual(gpu_type_of(server), "A800")

    def test_unknown_gpu_name_kept_as_is(self):
        server = Server(gpu_name=None)
        self.assertEqual(gpu_type_of(server), "unknown")


class TestDeriveProfile(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = _make_server(self.db)
        self.model = _make_model(self.db)

    def tearDown(self):
        self.db.close()

    def test_derive_cards_from_weight_and_vram(self):
        derived = derive_profile(self.db, self.model, "A800", SWR)
        # (65GB + 15GB) / 80GB = 1 张
        self.assertEqual(derived["gpu_count_derived"], 1)
        self.assertEqual(derived["source"], "derived")
        self.assertFalse(derived["verified"])

    def test_derive_multi_card(self):
        model = _make_model(self.db, name="Big-140B", weight_bytes=280_000_000_000)
        derived = derive_profile(self.db, model, "A800", SWR)
        # (280 + 15) / 80 = 3.69 → 4
        self.assertEqual(derived["gpu_count_derived"], 4)

    def test_derive_unknown_gpu_memory(self):
        derived = derive_profile(self.db, self.model, "UnknownGPU", SWR)
        self.assertIsNone(derived["gpu_count_derived"])
        self.assertIn("显存未知", derived["cards_reason"])

    def test_derive_missing_weight(self):
        model = _make_model(self.db, name="NoWeight", weight_bytes=None)
        derived = derive_profile(self.db, model, "A800", SWR)
        self.assertIn("权重未实测", derived["cards_reason"])


class TestResolvePriority(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = _make_server(self.db)
        self.model = _make_model(self.db)

    def tearDown(self):
        self.db.close()

    def _add_profile(self, image=SWR, locked=0, count=0, gpu_count=2, source="sediment"):
        row = StandardProfile(
            model_id=self.model.id,
            gpu_type="A800",
            image_ref=image,
            image_key=image_ref_key(image),
            gpu_count=gpu_count,
            is_locked=locked,
            source=source,
            success_count=count,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def test_no_profile_falls_back_to_derived(self):
        resolved = resolve_for_deploy(self.db, self.model, self.server, SWR)
        self.assertEqual(resolved["resolved_from"], "derived")
        self.assertFalse(resolved["verified"])

    def test_sedimented_profile_wins_over_derived(self):
        self._add_profile(count=3, gpu_count=2)
        resolved = resolve_for_deploy(self.db, self.model, self.server, SWR)
        self.assertEqual(resolved["resolved_from"], "sedimented")
        self.assertEqual(resolved["gpu_count"], 2)
        self.assertTrue(resolved["verified"])

    def test_locked_profile_wins(self):
        self._add_profile(count=1)
        # 不同版本 tag 的镜像，避免与 SWR 档案撞唯一键
        locked = self._add_profile(
            image="vllm/vllm-openai:v0.21.0", locked=1, count=0, gpu_count=4, source="manual"
        )
        resolved = resolve_for_deploy(self.db, self.model, self.server, "vllm/vllm-openai:v0.21.0")
        self.assertEqual(resolved["resolved_from"], "locked")
        self.assertEqual(resolved["gpu_count"], 4)
        self.assertTrue(resolved["verified"])

    def test_image_matched_by_normalized_key(self):
        # 档案存 SWR 前缀引用，请求用裸引用也能命中
        self._add_profile(image=SWR, count=2)
        resolved = resolve_for_deploy(self.db, self.model, self.server, BARE)
        self.assertEqual(resolved["resolved_from"], "sedimented")


class TestRecommendDefault(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = _make_server(self.db)
        self.model = _make_model(self.db)

    def tearDown(self):
        self.db.close()

    def test_no_profiles_returns_hint(self):
        rec = recommend_default(self.db, self.model.id)
        self.assertFalse(rec["found"])
        self.assertIn("标准方案", rec["hint"])

    def test_prefers_locked_then_count_then_recent(self):
        from datetime import datetime, timedelta

        older = StandardProfile(
            model_id=self.model.id, gpu_type="A800", image_ref=SWR,
            image_key=image_ref_key(SWR), gpu_count=2, success_count=5,
            last_success_at=datetime.utcnow() - timedelta(days=2),
        )
        locked = StandardProfile(
            model_id=self.model.id, gpu_type="L20", image_ref=SWR,
            image_key=image_ref_key(SWR), gpu_count=3, is_locked=1, success_count=1,
            last_success_at=datetime.utcnow() - timedelta(days=10),
        )
        self.db.add_all([older, locked])
        self.db.commit()
        rec = recommend_default(self.db, self.model.id)
        self.assertTrue(rec["found"])
        self.assertEqual(rec["profile"]["gpu_type"], "L20")  # 锁定优先

    def test_unverified_only_needs_verification(self):
        row = StandardProfile(
            model_id=self.model.id, gpu_type="A800", image_ref=SWR,
            image_key=image_ref_key(SWR), gpu_count=2, success_count=0,
        )
        self.db.add(row)
        self.db.commit()
        rec = recommend_default(self.db, self.model.id)
        self.assertTrue(rec["found"])
        self.assertTrue(rec["needs_verification"])


class TestSediment(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = _make_server(self.db)
        self.model = _make_model(self.db)

    def tearDown(self):
        self.db.close()

    def test_sediment_creates_and_increments(self):
        deploy = _make_deployment(self.db, self.server, self.model, SWR)
        row1 = sediment_from_success(self.db, deploy, self.server)
        self.assertIsNotNone(row1)
        self.assertEqual(row1.success_count, 1)
        self.assertEqual(row1.gpu_type, "A800")

        deploy2 = _make_deployment(
            self.db, self.server, self.model, BARE, port=34002, name="test-svc-2"
        )
        row2 = sediment_from_success(self.db, deploy2, self.server)
        self.assertEqual(row2.id, row1.id)  # upsert 同键不重复
        self.assertEqual(row2.success_count, 2)

    def test_locked_profile_params_unchanged_but_count_increases(self):
        deploy = _make_deployment(self.db, self.server, self.model, SWR, port=34001)
        row = sediment_from_success(self.db, deploy, self.server)
        row.base_port = 45000
        row.is_locked = 1
        self.db.commit()

        deploy2 = _make_deployment(
            self.db, self.server, self.model, SWR, port=34002, gpus="2,3", name="test-svc-2"
        )
        row2 = sediment_from_success(self.db, deploy2, self.server)
        self.assertEqual(row2.id, row.id)
        self.assertEqual(row2.base_port, 45000)  # 锁定不被覆盖
        self.assertEqual(row2.success_count, 2)  # 计数增加

    def test_degraded_deploy_does_not_wipe_profile_params(self):
        """回归：yaml_content 是渲染模板（解析不出 vLLM 参数）的成功部署，
        不能把已有档案的真实 vllm_command/gpu_count 清空。"""
        deploy = _make_deployment(self.db, self.server, self.model, SWR, gpus="0,1,2,3")
        # 先用带完整 inspect JSON 的部署沉淀出有真实参数的档案
        import json as _json
        deploy.yaml_content = _json.dumps({
            "name": "test-svc",
            "image": SWR,
            "gpu_ids": [0, 1, 2, 3],
            "argv": [
                "vllm", "serve", "/workspace/Qwen3-32B",
                "--tensor-parallel-size", "4",
                "--port", "34001",
                "--max-model-len", "32768",
            ],
            "env": ["PATH=/usr/bin"],
            "mounts": [],
            "model_path": "/opt/models/Qwen3-32B",
            "status": "running",
            "running": True,
        })
        self.db.commit()
        row = sediment_from_success(self.db, deploy, self.server)
        import json as _j
        cmd = _j.loads(row.vllm_command or "[]")
        self.assertIn("/workspace/Qwen3-32B", cmd)
        self.assertIn("32768", cmd)
        self.assertEqual(row.gpu_count, 4)

        # 再来一次「降级」成功部署：yaml_content 是渲染模板（非 inspect JSON）
        deploy2 = _make_deployment(
            self.db, self.server, self.model, SWR, port=34002, gpus="4,5", name="test-svc-2",
        )
        deploy2.yaml_content = "services:\n  vllm:\n    image: x\n    command: vllm"
        self.db.commit()
        row2 = sediment_from_success(self.db, deploy2, self.server)
        self.assertEqual(row2.id, row.id)
        # 关键断言：真实参数未被空值覆盖
        cmd2 = _j.loads(row2.vllm_command or "[]")
        self.assertIn("/workspace/Qwen3-32B", cmd2)
        self.assertIn("32768", cmd2)
        self.assertEqual(row2.gpu_count, 4)
        # 计数照常累加
        self.assertEqual(row2.success_count, 2)

    def test_degraded_first_deploy_records_gpu_count_from_deploy_row(self):
        """首个部署就是降级内容：档案 gpu_count 用部署行的 GPU 数，而不是恒 1。"""
        deploy = _make_deployment(self.db, self.server, self.model, SWR, gpus="0,1,2,3")
        deploy.yaml_content = "services:\n  vllm:\n    image: x\n"
        self.db.commit()
        row = sediment_from_success(self.db, deploy, self.server)
        self.assertIsNotNone(row)
        self.assertEqual(row.gpu_count, 4)


class TestAgentStandardDefaults(unittest.TestCase):
    """智能体 prepare_deployment：默认取标准方案 + deviations 标注。"""

    def setUp(self):
        self.db = _make_session()
        self.server = _make_server(self.db)
        self.model = _make_model(self.db)

    def tearDown(self):
        self.db.close()

    def _add_verified_profile(self):
        from datetime import datetime

        row = StandardProfile(
            model_id=self.model.id,
            gpu_type="A800",
            image_ref=SWR,
            image_key=image_ref_key(SWR),
            template_name="vllm-chat",
            service_type="chat",
            gpu_count=2,
            base_port=34001,
            success_count=3,
            last_success_at=datetime.utcnow(),
        )
        self.db.add(row)
        self.db.commit()
        return row

    def test_minimal_params_resolve_from_standard(self):
        from services.agent.tools.registry import prepare_deployment, ToolError

        self._add_verified_profile()
        result = prepare_deployment(self.db, server_id=self.server.id, model_id=self.model.id)
        params = result["params"]
        self.assertEqual(params["image"], SWR)
        self.assertEqual(params["template_name"], "vllm-chat")
        self.assertEqual(params["port"], 34001)
        self.assertEqual(params["_auto_gpu_count"], 2)
        self.assertEqual(result["resolved_from"], "sedimented")
        self.assertEqual(result["deviations"], [])
        self.assertEqual(params["gpus"], "")  # 自动挑卡标记

    def test_explicit_override_records_deviation(self):
        from services.agent.tools.registry import prepare_deployment

        self._add_verified_profile()
        result = prepare_deployment(
            self.db,
            server_id=self.server.id,
            model_id=self.model.id,
            port=35000,
        )
        self.assertEqual(result["params"]["port"], 35000)
        self.assertTrue(any("端口" in d for d in result["deviations"]))
        self.assertEqual(result["provenance"]["port"], "manual")

    def test_explicit_port_still_keeps_profile_vllm_command(self):
        from services.agent.tools.registry import prepare_deployment

        row = self._add_verified_profile()
        row.vllm_command = json.dumps(["/workspace/qwen", "--max-model-len", "8192"])
        self.db.commit()
        result = prepare_deployment(
            self.db,
            server_id=self.server.id,
            model_id=self.model.id,
            port=35000,
            gpus="2,3",
        )
        extra = result["params"].get("extra_env") or {}
        self.assertEqual(extra.get("vllm_command"), ["/workspace/qwen", "--max-model-len", "8192"])

    def test_missing_ids_rejected(self):
        from services.agent.tools.registry import prepare_deployment, ToolError

        with self.assertRaises(ToolError):
            prepare_deployment(self.db, service_name="x")

    def test_no_profile_and_no_image_errors(self):
        from services.agent.tools.registry import prepare_deployment, ToolError

        with self.assertRaises(ToolError) as ctx:
            prepare_deployment(self.db, server_id=self.server.id, model_id=self.model.id)
        self.assertIn("标准方案", str(ctx.exception))


class _FakeSSH:
    """替身 SSH：docker info 报 nvidia runtime；test -e 按可配置集合返回。"""

    def __init__(self, existing_paths: set[str] | None = None):
        self.existing = existing_paths or set()
        self.calls: list[str] = []

    def exec_command(self, cmd, timeout=120):
        self.calls.append(cmd)
        if "docker info" in cmd:
            return 0, '{"nvidia":{}}', ""
        if "test -e" in cmd:
            path = cmd.split("test -e ")[1].split(" ")[0].strip("'\"")
            return (0, "OK", "") if path in self.existing else (1, "", "")
        if "ls -1" in cmd:
            path = cmd.split("ls -1 ")[1].split(" ")[0].strip("'\"")
            return (0, "key_list\n", "") if path in self.existing else (1, "", "")
        if "find" in cmd and "safetensors" in cmd:
            path = cmd.split("test -d ")[1].split("&&")[0].strip().strip("'\"")
            return (0, "x.safetensors", "") if path in self.existing else (1, "", "")
        return 0, "", ""

    def close(self):
        pass


class TestCommandPreview(unittest.TestCase):
    """build_deploy_command_preview：docker run 生成 + 挂载存在性检查。"""

    def setUp(self):
        self.db = _make_session()
        self.server = _make_server(self.db)
        self.model = _make_model(self.db)
        self.model.key_path = "/data/keys/qwen"
        self.db.commit()

        from datetime import datetime
        self.profile = StandardProfile(
            model_id=self.model.id,
            gpu_type="A800",
            image_ref=SWR,
            image_key=image_ref_key(SWR),
            template_name="vllm-chat",
            service_type="chat",
            gpu_count=2,
            vllm_command=json.dumps([
                "/workspace/Qwen3-32B",
                "--chat-template", "/workspace/Qwen3-32B/chat_template.jinja",
            ]),
            extra_volumes=json.dumps(["/data/extra:/opt/extra:ro"]),
            base_port=34001,
            success_count=2,
            last_success_at=datetime.utcnow(),
        )
        self.db.add(self.profile)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _run(self, existing: set[str]):
        fake = _FakeSSH(existing)
        with patch("services.ssh_service.SSHService", return_value=fake):
            return build_deploy_command_preview(self.db, self.profile, self.server), fake

    def test_docker_run_contains_mounts_and_gpus(self):
        out, _ = self._run({"/opt/models/Qwen3-32B", "/opt/keys/Qwen3-32B", "/data/extra"})
        cmd = out["docker_run"]
        self.assertIn("docker run", cmd)
        self.assertIn("--runtime nvidia", cmd)  # nvidia runtime 探测为 runtime 模式
        self.assertIn("/opt/models/Qwen3-32B", cmd)
        self.assertIn("/opt/keys/Qwen3-32B:/opt/runtime_data", cmd)
        self.assertIn("/data/extra:/opt/extra", cmd)
        self.assertEqual(out["gpu_mode"], "runtime")
        self.assertEqual(out["mounts"] and all(m["exists"] for m in out["mounts"]), True)

    def test_missing_mounts_reported(self):
        # key 目录和 extra 挂载都不存在
        out, _ = self._run({"/opt/models/Qwen3-32B"})
        kinds = {m["kind"]: m["exists"] for m in out["mounts"]}
        self.assertTrue(kinds.get("model"))
        self.assertFalse(kinds.get("key_dir"))
        self.assertFalse(kinds.get("extra"))
        self.assertTrue(any("key 目录" in w for w in out["warnings"]))
        self.assertTrue(any("额外挂载" in w for w in out["warnings"]))

    def test_chat_template_path_covered_by_model_mount(self):
        # --chat-template /workspace/... 被模型挂载目标覆盖，不应告警
        out, _ = self._run({"/opt/models/Qwen3-32B", "/opt/keys/Qwen3-32B", "/data/extra"})
        self.assertFalse(any("chat-template" in w for w in out["warnings"]))

    def test_ssh_unreachable_degrades_gracefully(self):
        # SSH 连不通：仍能出命令，跳过挂载检查，给出降级警告
        class _DeadSSH(_FakeSSH):
            def exec_command(self, cmd, timeout=120):
                raise TimeoutError("timed out")

        dead = _DeadSSH()
        with patch("services.ssh_service.SSHService", return_value=dead):
            out = build_deploy_command_preview(self.db, self.profile, self.server)
        self.assertIn("docker run", out["docker_run"])
        self.assertEqual(out["mounts"], [])
        self.assertTrue(any("无法连接" in w for w in out["warnings"]))


if __name__ == "__main__":
    unittest.main()
