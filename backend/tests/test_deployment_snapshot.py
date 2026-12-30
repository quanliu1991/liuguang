"""部署方案库（DeploymentSnapshot）功能单测。

覆盖：
- serialize_deployment 从容器扫描 yaml_content 提取方案字段
- save_snapshot 同名幂等 upsert
- delete_runtime_deployment 自动落库
- build_clone_payload 兼容 snapshot source（duck-typed）
- Agent 工具 prepare_save_snapshot / prepare_deploy_from_snapshot / prepare_delete_snapshot
"""
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import (
    Base, Deployment, DeploymentSnapshot, Model, ModelLocation, Server,
)
from services.deployment_clone_service import build_clone_payload
from services.deployment_snapshot_service import (
    backfill_fingerprints, compute_fingerprint, delete_snapshot, get_snapshot,
    is_content_degraded, lineage_names, list_snapshots, merge_duplicate_snapshots,
    save_snapshot, serialize_deployment, snapshot_to_dict,
)


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _make_source_deploy(db, model_id: int, server_id: int = 1) -> Deployment:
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
        "env": ["PATH=/usr/bin", "SERVED_MODEL_NAME=m80_s42"],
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
        template_name="vllm-chat",
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


def _clone_deploy(db, deploy: Deployment, service_name: str, port: int = 0, gpus: str = "") -> Deployment:
    """复制源部署改服务名/端口/GPU——模拟同一部署方式的多实例。"""
    d = Deployment(
        service_name=service_name,
        server_id=deploy.server_id,
        model_id=deploy.model_id,
        image=deploy.image,
        port=port or deploy.port,
        gpus=gpus or deploy.gpus,
        status="running",
        yaml_content=deploy.yaml_content,
        from_source="scanned",
        service_type=deploy.service_type,
        template_name=deploy.template_name,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


class SerializeDeploymentTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80", gpu_required=2)
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)

    def test_extracts_core_fields(self):
        data = serialize_deployment(self.deploy)
        self.assertEqual(data["image"], "docker.das-security.cn/hb/vllm:v1")
        self.assertEqual(data["port"], 18411)
        self.assertEqual(data["gpu_count"], 2)
        self.assertEqual(data["source_model_path"], "/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.assertEqual(data["model_id"], self.model.id)
        self.assertEqual(data["template_name"], "vllm-chat")
        self.assertEqual(data["source_service_name"], "vllm-m5")

    def test_extracts_vllm_flags(self):
        data = serialize_deployment(self.deploy)
        self.assertEqual(data["vllm_flags"]["max_model_len"], "262144")
        self.assertEqual(data["vllm_flags"]["gpu_memory_utilization"], "0.90")
        self.assertEqual(data["vllm_flags"]["served_model_name"], "m80_s42")

    def test_filters_base_env(self):
        data = serialize_deployment(self.deploy)
        self.assertNotIn("PATH", data["extra_env"])


class SaveSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)

    def test_save_creates_snapshot(self):
        snap = save_snapshot(self.db, self.deploy)
        self.assertEqual(snap.name, "vllm-m5")
        self.assertEqual(snap.image, "docker.das-security.cn/hb/vllm:v1")
        self.assertEqual(snap.gpu_count, 2)

    def test_save_idempotent_same_name_and_source(self):
        s1 = save_snapshot(self.db, self.deploy)
        s2 = save_snapshot(self.db, self.deploy, description="第二次")
        self.assertEqual(s1.id, s2.id)
        # 只有一条
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 1)
        # description 被覆盖
        self.assertEqual(s2.description, "第二次")

    def test_save_different_source_creates_separate(self):
        d2 = Deployment(
            service_name="vllm-other", server_id=1, model_id=self.model.id,
            image="x", port=1, gpus="0", status="running",
        )
        self.db.add(d2)
        self.db.commit()
        save_snapshot(self.db, self.deploy, name="vllm-m5")  # 同名不同 source
        save_snapshot(self.db, d2, name="vllm-m5")
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 2)

    def test_list_snapshots_returns_dict_with_model_name(self):
        save_snapshot(self.db, self.deploy)
        rows = list_snapshots(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model_name"], "qwen36_35b")
        self.assertFalse(rows[0]["model_missing"])
        self.assertEqual(rows[0]["source_service_name"], "vllm-m5")

    def test_delete_snapshot(self):
        snap = save_snapshot(self.db, self.deploy)
        self.assertTrue(delete_snapshot(self.db, snap.id))
        self.assertFalse(delete_snapshot(self.db, snap.id))  # 再删返回 False


class FingerprintDedupTest(unittest.TestCase):
    """内容指纹去重：同一部署方式（不同服务名/端口/GPU 实例）只保留一条方案。"""

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)

    def test_same_content_different_service_name_single_snapshot(self):
        """核心回归：同一部署方式两个实例先后落库 → 只有 1 条方案。"""
        d2 = _clone_deploy(self.db, self.deploy, "vllm-m5-2", port=18412, gpus="2,3")
        s1 = save_snapshot(self.db, self.deploy)
        s2 = save_snapshot(self.db, d2)
        self.assertEqual(s1.id, s2.id)
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 1)
        # 方案名保留首条，不随实例名漂移；溯源指向最近实例
        self.assertEqual(s2.name, "vllm-m5")
        self.assertEqual(s2.source_service_name, "vllm-m5-2")
        self.assertEqual(s2.source_deployment_id, d2.id)

    def test_different_max_model_len_keeps_two(self):
        """max_model_len 不同是不同部署方式 → 两条方案。"""
        info = json.loads(self.deploy.yaml_content)
        info["argv"] = [a for a in info["argv"] if a != "262144"]
        info["argv"] += ["--max-model-len", "131072"]
        self.deploy.yaml_content = json.dumps(info, ensure_ascii=False)
        self.db.commit()
        d2 = _clone_deploy(self.db, self.deploy, "vllm-short-ctx")
        # d2 用改过的 yaml；把 deploy 还原成原始
        info["argv"] = [a if a != "131072" else "262144" for a in info["argv"]]
        self.deploy.yaml_content = json.dumps(info, ensure_ascii=False)
        self.db.commit()

        save_snapshot(self.db, self.deploy)
        save_snapshot(self.db, d2)
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 2)

    def test_port_and_image_registry_prefix_ignored(self):
        """端口与镜像仓库前缀不同不算新方案。"""
        d2 = _clone_deploy(self.db, self.deploy, "vllm-m5-3", port=28411)
        s1 = save_snapshot(self.db, self.deploy)
        s2 = save_snapshot(self.db, d2)
        self.assertEqual(s1.id, s2.id)
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 1)

    def test_manual_rename_updates_in_place(self):
        """手动命名保存同内容 → 更新已有方案并改名，不新建。"""
        s1 = save_snapshot(self.db, self.deploy)
        s2 = save_snapshot(self.db, self.deploy, name="我的专用方案", description="备注")
        self.assertEqual(s1.id, s2.id)
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 1)
        self.assertEqual(s2.name, "我的专用方案")
        self.assertEqual(s2.description, "备注")

    def test_api_key_env_not_in_fingerprint(self):
        """换 API key 不算换方案（密钥类 env 不参与指纹）。"""
        data1 = serialize_deployment(self.deploy)
        # key 值变化不影响指纹
        self.assertEqual(
            compute_fingerprint(data1),
            compute_fingerprint({**data1, "extra_env": {**data1["extra_env"], "VLLM_API_KEY": "sk-new"}}),
        )
        # 带 key 与不带 key 指纹一致
        data2 = dict(data1)
        data2["extra_env"] = {**data1["extra_env"], "VLLM_API_KEY": "sk-old"}
        self.assertEqual(compute_fingerprint(data1), compute_fingerprint(data2))

    def test_lineage_names_strip_suffixes(self):
        self.assertEqual(lineage_names("vllm-bi-2-from-plan"), {"vllm-bi-2-from-plan", "vllm-bi-2", "vllm-bi"})
        self.assertEqual(lineage_names("hn-chat-v4-1"), {"hn-chat-v4-1", "hn-chat-v4"})
        self.assertEqual(lineage_names(None), set())

    def test_degraded_content_absorbed(self):
        """降级内容（无 vLLM 参数，如 -from-plan 再落库）吸附进完整方案，不覆盖内容。"""
        s1 = save_snapshot(self.db, self.deploy)
        # 造一个从方案实例化再删除的部署：yaml 是渲染模板（解析不出 vLLM 参数）
        degraded_deploy = Deployment(
            service_name="vllm-m5-from-plan",
            server_id=self.deploy.server_id,
            model_id=self.model.id,
            image=self.deploy.image,
            port=28411,
            gpus="0,1",
            status="running",
            yaml_content="services:\n  vllm:\n    image: x",  # 非 docker inspect JSON
            from_source="manual",
            service_type="chat",
            template_name="vllm-chat",
        )
        self.db.add(degraded_deploy)
        self.db.commit()
        s2 = save_snapshot(self.db, degraded_deploy)
        self.assertEqual(s2.id, s1.id)
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 1)
        # 完整内容未被空值覆盖
        self.db.refresh(s2)
        self.assertIn("262144", s2.vllm_flags)
        self.assertEqual(s2.source_service_name, "vllm-m5-from-plan")


class MergeDuplicateSnapshotsTest(unittest.TestCase):
    """merge_duplicate_snapshots 存量合并规则验证。"""

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)

    def _make_row(self, name: str, source_name: str = "", **overrides) -> DeploymentSnapshot:
        data = serialize_deployment(self.deploy)
        kwargs = dict(
            name=name,
            source_service_name=source_name or name,
            image=data["image"],
            model_id=data["model_id"],
            source_model_path=data["source_model_path"],
            port=data["port"],
            gpu_count=data["gpu_count"],
            template_name=data["template_name"],
            service_type=data["service_type"],
            extra_env=json.dumps(data["extra_env"], ensure_ascii=False),
            vllm_flags=json.dumps(data["vllm_flags"], ensure_ascii=False),
            vllm_command=json.dumps(data["vllm_command"], ensure_ascii=False),
            is_vllm_serve_style=data["is_vllm_serve_style"],
            extra_volumes=json.dumps(data["extra_volumes"], ensure_ascii=False),
            source_deployment_id=None,
            source_server_id=1,
            yaml_content="",
        )
        kwargs.update(overrides)
        snap = DeploymentSnapshot(**kwargs)
        self.db.add(snap)
        self.db.commit()
        self.db.refresh(snap)
        return snap

    def test_merge_keeps_manual_name_earliest_with_latest_content(self):
        """3 条同指纹（1 手动命名 + 2 自动）：合并后剩 1 条、名字为手动名、内容取最新。"""
        from datetime import datetime as dt, timedelta

        manual = self._make_row("推理一致性测试", source_name="vllm-m5", description="手动描述")
        auto1 = self._make_row("vllm-m5")
        # auto2 内容更新（max_model_len 换值 → 需同指纹，所以只改内容性字段之一之外的列）
        auto2 = self._make_row("vllm-m5-2", yaml_content="newer-yaml")
        # 让 auto2.updated_at 最新（SQLite 秒级精度，手动拨表）
        auto2.updated_at = dt.utcnow() + timedelta(seconds=5)
        auto1.updated_at = dt.utcnow()
        manual.updated_at = dt.utcnow() - timedelta(seconds=10)
        self.db.commit()

        result = merge_duplicate_snapshots(self.db)
        self.assertEqual(result["merged_groups"], 1)
        self.assertEqual(result["deleted_rows"], 2)
        remaining = self.db.query(DeploymentSnapshot).all()
        self.assertEqual(len(remaining), 1)
        keeper = remaining[0]
        self.assertEqual(keeper.id, manual.id)
        self.assertEqual(keeper.name, "推理一致性测试")
        self.assertEqual(keeper.description, "手动描述")
        self.assertEqual(keeper.yaml_content, "newer-yaml")  # 内容取最新
        # 幂等：再跑一次不动
        result2 = merge_duplicate_snapshots(self.db)
        self.assertEqual(result2["deleted_rows"], 0)

    def test_merge_absorbs_degraded_from_plan_rows(self):
        """降级行（-from-plan，内容空）按谱系吸附进完整方案。"""
        full = self._make_row("vllm-bi", source_name="vllm-bi")
        degraded = self._make_row(
            "vllm-bi-2-from-plan", source_name="vllm-bi-2-from-plan",
            vllm_command="[]", vllm_flags="{}", extra_volumes="[]", yaml_content="",
        )
        result = merge_duplicate_snapshots(self.db)
        self.assertEqual(result["deleted_rows"], 1)
        remaining = self.db.query(DeploymentSnapshot).all()
        self.assertEqual(len(remaining), 1)
        keeper = remaining[0]
        self.assertEqual(keeper.id, full.id)
        # 完整内容未被空值覆盖
        self.assertIn("262144", keeper.vllm_flags)

    def test_backfill_fingerprints(self):
        """历史行（指纹为空）补算指纹。"""
        snap = self._make_row("vllm-m5")
        snap.content_fingerprint = None
        self.db.commit()
        patched = backfill_fingerprints(self.db)
        self.assertEqual(patched, 1)
        self.db.refresh(snap)
        self.assertTrue(snap.content_fingerprint)
        self.assertEqual(backfill_fingerprints(self.db), 0)  # 幂等


class AutoSnapshotOnDeleteTest(unittest.TestCase):
    """delete_runtime_deployment 自动落库验证。"""

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/x")
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)

    @mock.patch("services.agent.action_executor.get_server")
    def test_delete_triggers_snapshot(self, mock_get_server):
        mock_get_server.return_value = None  # 无服务器配置 → 跳过远程删除
        from services.agent.action_executor import delete_runtime_deployment
        result = delete_runtime_deployment(self.db, self.deploy.id)
        self.assertEqual(result["status"], "deleted")
        # 方案表多了一条
        snaps = self.db.query(DeploymentSnapshot).all()
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0].source_service_name, "vllm-m5")
        self.assertEqual(snaps[0].gpu_count, 2)

    @mock.patch("services.agent.action_executor.SSHService")
    @mock.patch("services.agent.action_executor.get_server")
    def test_delete_keeps_row_when_remote_rm_fails(self, mock_get_server, mock_ssh_cls):
        mock_get_server.return_value = mock.Mock(
            ip="1.1.1.1", ssh_user="root", ssh_key=None, ssh_port=22,
        )
        ssh = mock.Mock()
        ssh.exec_command.return_value = (1, "", "permission denied")
        mock_ssh_cls.return_value = ssh
        from services.agent.action_executor import ActionExecutorError, delete_runtime_deployment
        with self.assertRaises(ActionExecutorError):
            delete_runtime_deployment(self.db, self.deploy.id)
        self.assertIsNotNone(self.db.query(Deployment).filter_by(id=self.deploy.id).first())


class BuildClonePayloadFromSnapshotTest(unittest.TestCase):
    """snapshot 直接传 build_clone_payload 验证 duck-typed 兼容。"""

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        src_srv = Server(name="src", ip="1.1.1.1", ssh_user="root")
        tgt_srv = Server(name="tgt", ip="2.2.2.2", ssh_user="root")
        self.db.add_all([src_srv, tgt_srv])
        self.db.commit()
        for s in (src_srv, tgt_srv):
            self.db.refresh(s)
        self.db.refresh(self.model)
        self.src_srv, self.tgt_srv = src_srv, tgt_srv
        self.deploy = _make_source_deploy(self.db, self.model.id, src_srv.id)
        # 在目标服务器登记模型位置（避免 _target_model_missing 误报）
        self.db.add(ModelLocation(model_id=self.model.id, server_id=tgt_srv.id, path="/data/qwen36_35b"))
        self.db.commit()

    def test_payload_from_snapshot(self):
        snap = save_snapshot(self.db, self.deploy)
        payload = build_clone_payload(self.db, snap, self.tgt_srv, gpus="4,5", port=29000)
        # 服务名默认 -from-plan 后缀
        self.assertEqual(payload["service_name"], "vllm-m5-from-plan")
        self.assertEqual(payload["model_id"], self.model.id)
        self.assertEqual(payload["image"], "docker.das-security.cn/hb/vllm:v1")
        self.assertEqual(payload["gpus"], "4,5")
        self.assertEqual(payload["port"], 29000)
        # vLLM 参数从 snapshot 还原
        self.assertEqual(payload["extra_env"].get("MAX_MODEL_LEN"), "262144")
        self.assertEqual(payload["extra_env"].get("GPU_MEMORY_UTILIZATION"), "0.90")
        # tp_size 按目标 GPU 数重算
        self.assertEqual(payload["extra_env"].get("TENSOR_PARALLEL_SIZE"), "2")
        self.assertTrue(payload["_source_is_snapshot"])

    def test_payload_service_name_collision_appends_suffix(self):
        snap = save_snapshot(self.db, self.deploy)
        self.db.add(Deployment(
            service_name="vllm-m5-from-plan", server_id=self.tgt_srv.id,
            model_id=self.model.id, image="x", port=1, gpus="0", status="running",
        ))
        self.db.commit()
        payload = build_clone_payload(self.db, snap, self.tgt_srv, gpus="4,5", port=29000)
        self.assertEqual(payload["service_name"], "vllm-m5-from-plan1")

    def test_snapshot_model_id_direct_lookup(self):
        """snapshot.model_id 优先用，找不到再走路径反查。"""
        snap = save_snapshot(self.db, self.deploy)
        # 删掉 Model.path 让路径反查失败，验证 model_id 直查兜底
        self.model.path = "/other/path"
        self.db.commit()
        payload = build_clone_payload(self.db, snap, self.tgt_srv, gpus="4,5", port=29000)
        self.assertEqual(payload["model_id"], self.model.id)


class AgentToolsTest(unittest.TestCase):
    """Agent 工具：prepare_save_snapshot / prepare_deploy_from_snapshot / prepare_delete_snapshot。"""

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        src_srv = Server(name="src", ip="1.1.1.1", ssh_user="root")
        tgt_srv = Server(name="tgt", ip="2.2.2.2", ssh_user="root")
        self.db.add_all([self.model, src_srv, tgt_srv])
        self.db.commit()
        for x in (self.model, src_srv, tgt_srv):
            self.db.refresh(x)
        self.src_srv, self.tgt_srv = src_srv, tgt_srv
        self.deploy = _make_source_deploy(self.db, self.model.id, src_srv.id)
        self.db.add(ModelLocation(model_id=self.model.id, server_id=tgt_srv.id, path="/data/qwen36_35b"))
        self.db.commit()

    def test_prepare_save_snapshot(self):
        from services.agent.tools.registry import invoke_tool
        result = invoke_tool(self.db, "prepare_save_snapshot", {
            "deployment_id": self.deploy.id, "name": "my-plan", "description": "测试",
        })
        self.assertEqual(result["action_type"], "save_snapshot")
        self.assertEqual(result["params"]["name"], "my-plan")
        self.assertEqual(result["params"]["service_name"], "vllm-m5")

    def test_list_snapshots_tool(self):
        from services.agent.tools.registry import invoke_tool
        save_snapshot(self.db, self.deploy)
        result = invoke_tool(self.db, "list_deployment_snapshots", {})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source_service_name"], "vllm-m5")

    def test_get_snapshot_tool(self):
        from services.agent.tools.registry import invoke_tool
        snap = save_snapshot(self.db, self.deploy)
        result = invoke_tool(self.db, "get_deployment_snapshot", {"snapshot_id": snap.id})
        self.assertEqual(result["name"], "vllm-m5")
        self.assertEqual(result["vllm_flags"].get("max_model_len"), "262144")

    def test_prepare_deploy_from_snapshot(self):
        from services.agent.tools.registry import invoke_tool
        snap = save_snapshot(self.db, self.deploy)
        result = invoke_tool(self.db, "prepare_deploy_from_snapshot", {
            "snapshot_id": snap.id, "target_server_id": self.tgt_srv.id,
            "gpus": "4,5", "port": 29000,
        })
        self.assertEqual(result["action_type"], "deploy_from_snapshot")
        self.assertEqual(result["params"]["snapshot_id"], snap.id)
        self.assertEqual(result["params"]["service_name"], "vllm-m5-from-plan")
        self.assertEqual(result["params"]["gpus"], "4,5")
        self.assertEqual(result["params"]["port"], 29000)

    def test_prepare_delete_snapshot(self):
        from services.agent.tools.registry import invoke_tool
        snap = save_snapshot(self.db, self.deploy)
        result = invoke_tool(self.db, "prepare_delete_snapshot", {"snapshot_id": snap.id})
        self.assertEqual(result["action_type"], "delete_snapshot")
        # 提示不影响运行实例
        self.assertIn("不会卸载", "".join(result["warnings"]))

    def test_executor_save_and_delete_snapshot(self):
        import hashlib
        from database.models import AgentAction
        from services.agent.action_executor import ActionExecutor
        executor = ActionExecutor()

        def _make_action(action_type: str, params: dict) -> AgentAction:
            params_json = json.dumps(params, ensure_ascii=False, sort_keys=True)
            a = AgentAction(
                conversation_id=1,
                action_type=action_type,
                status="confirmed",
                params_json=params_json,
                params_hash=hashlib.sha256(params_json.encode()).hexdigest(),
            )
            self.db.add(a)
            self.db.commit()
            self.db.refresh(a)
            return a

        # save_snapshot
        action = _make_action("save_snapshot", {
            "deployment_id": self.deploy.id, "name": "my-plan",
        })
        executor.execute(self.db, action.id)
        self.db.refresh(action)
        self.assertEqual(action.status, "succeeded")
        snaps = self.db.query(DeploymentSnapshot).all()
        self.assertEqual(len(snaps), 1)
        # delete_snapshot
        action2 = _make_action("delete_snapshot", {
            "snapshot_id": snaps[0].id, "name": snaps[0].name,
        })
        executor.execute(self.db, action2.id)
        self.db.refresh(action2)
        self.assertEqual(action2.status, "succeeded")
        self.assertEqual(self.db.query(DeploymentSnapshot).count(), 0)


class SnapshotExtraVolumesTest(unittest.TestCase):
    """方案库保存/读取时透传 extra_volumes / VLLM_BATCH_INVARIANT 等业务环境变量。

    背景：方案部署后容器行为与原部署不一致（12 条 vLLM 源码 overlay 挂载丢失、
    VLLM_BATCH_INVARIANT=1 等关键环境变量丢失）。save_snapshot 必须把
    spec["extra_volumes"] 落库，snapshot_to_dict / _snapshot_spec 必须能读出来。
    """

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        self.db.commit()
        self.db.refresh(self.model)
        self.deploy = _make_source_deploy(self.db, self.model.id)
        # 注入 vllm-bi 风格的 overlay 挂载和 BI 环境变量
        info = json.loads(self.deploy.yaml_content)
        info["mounts"] = [
            {"Source": "/home/zhaoyu/models/qwen36_35b/hf_step80",
             "Destination": "/workspace/qwen36_35b", "Mode": "ro"},
            {"Source": "/home/vllm_BI/overlay/v1/core/sched/scheduler.py",
             "Destination": "/usr/local/lib/python3.12/dist-packages/vllm/v1/core/sched/scheduler.py",
             "Mode": "ro"},
            {"Source": "/etc/localtime", "Destination": "/etc/localtime", "Mode": "ro"},
        ]
        info["env"] = [
            "PATH=/usr/bin",
            "VLLM_BATCH_INVARIANT=1",
            "VLLM_NO_USAGE_STATS=1",
            "PYTHONDONTWRITEBYTECODE=1",
        ]
        self.deploy.yaml_content = json.dumps(info, ensure_ascii=False)
        self.db.commit()

    def test_snapshot_roundtrip_keeps_overlay_and_env(self):
        snap = save_snapshot(self.db, self.deploy)
        d = snapshot_to_dict(snap, self.db)
        # overlay 挂载原样保留（含 :ro）
        self.assertIn("extra_volumes", d)
        overlay = [v for v in d["extra_volumes"] if "vllm_BI/overlay" in v]
        self.assertEqual(len(overlay), 1)
        self.assertTrue(overlay[0].endswith(":ro"))
        # 模型挂载和 localtime 不应出现
        for v in d["extra_volumes"]:
            self.assertNotIn("hf_step80", v)
            self.assertNotIn("localtime", v)
        # BI 环境变量保留
        ee = d["extra_env"]
        self.assertEqual(ee.get("VLLM_BATCH_INVARIANT"), "1")
        self.assertEqual(ee.get("VLLM_NO_USAGE_STATS"), "1")
        self.assertEqual(ee.get("PYTHONDONTWRITEBYTECODE"), "1")

    def test_build_payload_from_snapshot_keeps_extra_volumes(self):
        """方案部署（build_clone_payload with snapshot source）也必须带 extra_volumes。"""
        snap = save_snapshot(self.db, self.deploy)
        tgt = Server(name="tgt", ip="2.2.2.2", ssh_user="root")
        self.db.add(tgt)
        self.db.commit()
        self.db.refresh(tgt)
        with mock.patch("services.deployment_clone_service.pick_free_gpus", return_value="0,1"), \
             mock.patch("services.deployment_clone_service.pick_free_port", return_value=29000), \
             mock.patch("services.deployment_clone_service._model_missing_on_target", return_value=False):
            payload = build_clone_payload(self.db, snap, tgt, gpus="0,1", port=29000)
        self.assertIn("extra_volumes", payload)
        overlay = [v for v in payload["extra_volumes"] if "vllm_BI/overlay" in v]
        self.assertEqual(len(overlay), 1)
        self.assertEqual(payload["extra_env"].get("VLLM_BATCH_INVARIANT"), "1")


class ProposalParamsContractTest(unittest.TestCase):
    """P0 回归：克隆/方案实例化提案必须携带 vLLM 关键参数（两头契约）。

    背景：prepare_clone_deployment / prepare_deploy_from_snapshot 曾只带 extra_env，
    丢失 vllm_command / is_vllm_serve_style / extra_volumes / _source_model_path，
    导致 executor 端恒取默认值——vllm serve 风格镜像克隆必然 unrecognized arguments，
    overlay 挂载静默丢失。
    """

    def setUp(self):
        self.db = _make_db()
        self.model = Model(name="qwen36_35b", path="/home/zhaoyu/models/qwen36_35b/hf_step80")
        self.db.add(self.model)
        src_srv = Server(name="src", ip="1.1.1.1", ssh_user="root")
        tgt_srv = Server(name="tgt", ip="2.2.2.2", ssh_user="root")
        self.db.add_all([self.model, src_srv, tgt_srv])
        self.db.commit()
        for x in (self.model, src_srv, tgt_srv):
            self.db.refresh(x)
        self.src_srv, self.tgt_srv = src_srv, tgt_srv
        # 带 overlay 挂载与 BI env 的源部署（同 SnapshotExtraVolumesTest）
        self.deploy = _make_source_deploy(self.db, self.model.id, src_srv.id)
        info = json.loads(self.deploy.yaml_content)
        info["mounts"] = [
            {"Source": "/home/zhaoyu/models/qwen36_35b/hf_step80",
             "Destination": "/workspace/qwen36_35b", "Mode": "ro"},
            {"Source": "/home/vllm_BI/overlay/v1/core/sched/scheduler.py",
             "Destination": "/usr/local/lib/python3.12/dist-packages/vllm/v1/core/sched/scheduler.py",
             "Mode": "ro"},
        ]
        info["env"] = ["PATH=/usr/bin", "VLLM_BATCH_INVARIANT=1"]
        self.deploy.yaml_content = json.dumps(info, ensure_ascii=False)
        self.db.add(ModelLocation(model_id=self.model.id, server_id=tgt_srv.id, path="/data/qwen36_35b"))
        self.db.commit()

    def test_prepare_clone_deployment_carries_vllm_params(self):
        """克隆提案 params 必须包含 executor 消费的全部 vLLM 键。"""
        from services.agent.tools.registry import invoke_tool
        result = invoke_tool(self.db, "prepare_clone_deployment", {
            "deployment_id": self.deploy.id,
            "target_server_id": self.tgt_srv.id,
            "gpus": "4,5", "port": 29000,
        })
        self.assertEqual(result["action_type"], "clone_deployment")
        p = result["params"]
        self.assertIn("vllm_command", p)
        self.assertIn("is_vllm_serve_style", p)
        self.assertIn("extra_volumes", p)
        self.assertIn("_source_model_path", p)
        # overlay 挂载必须出现在提案参数里（否则克隆后行为与原部署不一致）
        overlay = [v for v in p["extra_volumes"] if "vllm_BI/overlay" in v]
        self.assertEqual(len(overlay), 1)
        self.assertEqual(p["_source_model_path"], "/home/zhaoyu/models/qwen36_35b/hf_step80")

    def test_prepare_deploy_from_snapshot_carries_vllm_params(self):
        """方案实例化提案同样必须携带 vLLM 键。"""
        from services.agent.tools.registry import invoke_tool
        from services.deployment_snapshot_service import save_snapshot
        snap = save_snapshot(self.db, self.deploy)
        result = invoke_tool(self.db, "prepare_deploy_from_snapshot", {
            "snapshot_id": snap.id,
            "target_server_id": self.tgt_srv.id,
            "gpus": "4,5", "port": 29000,
        })
        self.assertEqual(result["action_type"], "deploy_from_snapshot")
        p = result["params"]
        self.assertIn("vllm_command", p)
        self.assertIn("is_vllm_serve_style", p)
        self.assertIn("extra_volumes", p)
        self.assertIn("_source_model_path", p)
        overlay = [v for v in p["extra_volumes"] if "vllm_BI/overlay" in v]
        self.assertEqual(len(overlay), 1)

    def test_new_action_types_accepted_by_propose_action(self):
        """clone/save/delete/deploy_from_snapshot 四类动作类型必须能通过提案校验。"""
        from api.agent import propose_action
        from database.models import AgentConversation
        conv = AgentConversation(title="t", status="idle")
        self.db.add(conv)
        self.db.commit()
        self.db.refresh(conv)
        for action_type in (
            "clone_deployment",
            "save_snapshot",
            "delete_snapshot",
            "deploy_from_snapshot",
        ):
            action, _token = propose_action(
                self.db,
                conversation_id=conv.id,
                action_type=action_type,
                params={"k": "v"},
                warnings=[],
            )
            self.assertEqual(action.action_type, action_type, action_type)


if __name__ == "__main__":
    unittest.main()
