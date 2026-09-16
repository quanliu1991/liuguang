"""数据一致性回归测试。

覆盖：
1. 级联删除（delete_model / delete_server）不再留下孤儿 ModelLocation，引用 Deployment 置 failed
2. Model.path ↔ ModelLocation 协同（sync_model_path / delete_location 联动）
3. weight/vram 变更 → gpu_required 重算（sync_model_gpu_required）
4. upsert_location 自动回填 Model.weight_bytes
5. 重复 upsert 不会产生重复行
6. create_deployment 并发冲突返回友好 ValueError 而非 IntegrityError
7. init_db 孤儿清理 + 卡死 conversation 重置
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import (
    Base,
    Deployment,
    Model,
    ModelLocation,
    Server,
    AgentConversation,
)
from api.model import create_model, delete_model, update_model, ModelCreate, ModelUpdate
from api.server import delete_server
from api.deploy import create_deployment, DeployCreate
from services.model_location_service import (
    delete_location,
    patch_vram,
    sync_model_gpu_required,
    sync_model_path,
    upsert_location,
)


def _make_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class CascadeDeleteTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="gpu-a", ip="10.0.0.8", ssh_user="root", gpu_count=2)
        self.db.add(self.server)
        self.db.commit()
        self.db.refresh(self.server)
        self.model = create_model(self.db, ModelCreate(name="qwen", path="/m"))

    def tearDown(self):
        self.db.close()

    def test_delete_model_cleans_locations_and_fails_deployments(self):
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/qwen", size_bytes=1000, verified=True)
        deploy = create_deployment(self.db, DeployCreate(
            service_name="svc", server_id=self.server.id, model_id=self.model.id,
            image="vllm", port=8000, gpus="0"))
        deploy.status = "running"
        self.db.commit()

        self.assertTrue(delete_model(self.db, self.model.id))
        # ModelLocation 已清空
        self.assertEqual(
            self.db.query(ModelLocation).filter(ModelLocation.model_id == self.model.id).count(), 0)
        # 引用 Deployment 状态置 failed（保留记录供审计）
        refreshed = self.db.query(Deployment).filter(Deployment.id == deploy.id).one()
        self.assertEqual(refreshed.status, "failed")
        # Model 行已删除
        self.assertIsNone(self.db.query(Model).filter(Model.id == self.model.id).first())

    def test_delete_server_cleans_locations_and_fails_deployments(self):
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/qwen", verified=True)
        deploy = create_deployment(self.db, DeployCreate(
            service_name="svc", server_id=self.server.id, model_id=self.model.id,
            image="vllm", port=8000, gpus="0"))
        deploy.status = "running"
        self.db.commit()

        self.assertTrue(delete_server(self.db, self.server.id))
        self.assertEqual(
            self.db.query(ModelLocation).filter(ModelLocation.server_id == self.server.id).count(), 0)
        refreshed = self.db.query(Deployment).filter(Deployment.id == deploy.id).one()
        self.assertEqual(refreshed.status, "failed")
        self.assertIsNone(self.db.query(Server).filter(Server.id == self.server.id).first())


class PathLocationSyncTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="gpu-a", ip="10.0.0.8", ssh_user="root")
        self.db.add(self.server)
        self.db.commit()
        self.db.refresh(self.server)
        self.model = create_model(self.db, ModelCreate(name="qwen"))

    def tearDown(self):
        self.db.close()

    def test_create_model_with_path_adds_placeholder_location(self):
        # path 已填但无 location → 协同创建占位 location
        m = create_model(self.db, ModelCreate(name="with-path", path="/data/qwen"))
        locs = self.db.query(ModelLocation).filter(ModelLocation.model_id == m.id).all()
        self.assertEqual(len(locs), 1)
        self.assertEqual(locs[0].path, "/data/qwen")

    def test_location_added_backfills_model_path(self):
        # path 为空 + 添加 location → 协同回填 path
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/models/qwen", verified=True)
        self.db.refresh(self.model)
        self.assertEqual(self.model.path, "/data/models/qwen")

    def test_delete_location_clears_path_when_it_was_the_last(self):
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/models/qwen", verified=True)
        self.db.refresh(self.model)
        self.assertEqual(self.model.path, "/data/models/qwen")
        loc = self.db.query(ModelLocation).filter(ModelLocation.model_id == self.model.id).one()
        self.assertTrue(delete_location(self.db, self.model.id, loc.id))
        self.db.refresh(self.model)
        # 旧库 models.path 仍可能 NOT NULL，清空用 '' 而不是 None
        self.assertIn(self.model.path, (None, ""))

    def test_upsert_location_backfills_weight_bytes(self):
        # weight 未填时，location.size_bytes 自动回填 Model.weight_bytes
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/qwen", size_bytes=71_926_856_475, verified=True)
        self.db.refresh(self.model)
        self.assertEqual(self.model.weight_bytes, 71_926_856_475)

    def test_upsert_does_not_overwrite_existing_weight(self):
        self.model.weight_bytes = 1_000_000_000
        self.db.commit()
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/qwen", size_bytes=71_926_856_475, verified=True)
        self.db.refresh(self.model)
        self.assertEqual(self.model.weight_bytes, 1_000_000_000)

    def test_duplicate_upsert_creates_single_row(self):
        # 并发 / 重复调用 upsert 不得产生多条 (model, server) 行
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/qwen", verified=True)
        upsert_location(self.db, model_id=self.model.id, server_id=self.server.id,
                        path="/data/qwen-v2", verified=True)
        count = self.db.query(ModelLocation).filter(
            ModelLocation.model_id == self.model.id,
            ModelLocation.server_id == self.server.id,
        ).count()
        self.assertEqual(count, 1)


class GpuRequiredSyncTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="a800", ip="10.0.0.8", ssh_user="root",
                             gpu_name="A800", gpu_memory_mi=81920)
        self.db.add(self.server)
        self.db.commit()
        self.db.refresh(self.server)
        self.model = create_model(self.db, ModelCreate(name="qwen"))

    def tearDown(self):
        self.db.close()

    def test_weight_change_recomputes_gpu_required(self):
        # 67GB + 15GB = 82GB / 80GB A800 → 2 卡
        patch_vram(self.db, model_id=self.model.id, weight_bytes=71_926_856_475)
        self.db.refresh(self.model)
        self.assertEqual(self.model.gpu_required, 2)

    def test_explicit_gpu_required_wins(self):
        # 用户显式给的卡数不被自动估算覆盖
        update_model(self.db, self.model.id, ModelUpdate(weight_bytes=71_926_856_475))
        update_model(self.db, self.model.id, ModelUpdate(gpu_required=4))
        self.db.refresh(self.model)
        self.assertEqual(self.model.gpu_required, 4)

    def test_override_skips_weight_math(self):
        # vram_override_gb 显式给出 → needed = override，cards = ceil(override / mem)
        patch_vram(self.db, model_id=self.model.id, vram_override_gb=160)
        self.db.refresh(self.model)
        self.assertEqual(self.model.gpu_required, 2)


class DeploymentCreateIntegrityTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_session()
        self.server = Server(name="gpu-a", ip="10.0.0.8", ssh_user="root")
        self.model = Model(name="qwen", path="/m", gpu_required=1)
        self.db.add_all([self.server, self.model])
        self.db.commit()
        self.db.refresh(self.server)
        self.db.refresh(self.model)

    def tearDown(self):
        self.db.close()

    def test_running_conflict_raises_value_error(self):
        # 第一次创建 → status=pending，第二次创建会先删除 pending 旧记录再插入（合理）
        d1 = create_deployment(self.db, DeployCreate(
            service_name="svc", server_id=self.server.id, model_id=self.model.id,
            image="vllm", port=8000, gpus="0"))
        d1.status = "running"  # 模拟已在运行
        self.db.commit()
        # running 状态同名重建 → 必须拒绝
        with self.assertRaises(ValueError):
            create_deployment(self.db, DeployCreate(
                service_name="svc", server_id=self.server.id, model_id=self.model.id,
                image="vllm", port=8000, gpus="0"))

    def test_pending_conflict_replaces_old(self):
        # pending 状态的旧记录允许被同名重建替换（部署失败重试场景）
        create_deployment(self.db, DeployCreate(
            service_name="svc2", server_id=self.server.id, model_id=self.model.id,
            image="vllm", port=8001, gpus="0"))
        d2 = create_deployment(self.db, DeployCreate(
            service_name="svc2", server_id=self.server.id, model_id=self.model.id,
            image="vllm", port=8001, gpus="0"))
        self.assertEqual(d2.status, "pending")
        # 旧的 pending 行已被替换（不是新增一条同名）
        count = self.db.query(Deployment).filter(
            Deployment.service_name == "svc2",
            Deployment.server_id == self.server.id,
        ).count()
        self.assertEqual(count, 1)

    def test_duplicate_model_name_raises_value_error(self):
        create_model(self.db, ModelCreate(name="qwen2"))
        with self.assertRaises(ValueError):
            create_model(self.db, ModelCreate(name="qwen2"))

    def test_duplicate_server_ip_raises_value_error(self):
        from api.server import create_server, ServerCreate
        create_server(self.db, ServerCreate(name="s1", ip="10.0.0.9", ssh_user="root"))
        with self.assertRaises(ValueError):
            create_server(self.db, ServerCreate(name="s2", ip="10.0.0.9", ssh_user="root"))


class InitDbOrphanCleanupTest(unittest.TestCase):
    """init_db 启动时清理孤儿数据 + 重置卡死 conversation。"""

    def _make_db_file(self) -> str:
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(path)
        return path

    def test_stuck_running_conversation_is_reset(self):
        from database.models import init_db, DATABASE_URL

        db_file = self._make_db_file()
        old_url = os.environ.get("LIUGUANG_DATABASE_URL")
        try:
            os.environ["LIUGUANG_DATABASE_URL"] = f"sqlite:///{db_file}"
            os.environ["LIUGUANG_ALLOW_DB_CREATE"] = "1"
            # 重新 import 才能让 init_db 用新的 DATABASE_URL
            import importlib
            import database.models as dm
            importlib.reload(dm)
            dm.init_db()
            # 造一条 status='running' 的会话 + 一条孤儿 ModelLocation
            sess = dm.SessionLocal()
            conv = dm.AgentConversation(title="t", status="running")
            sess.add(conv)
            sess.add(dm.ModelLocation(model_id=999, server_id=999, path="/x"))
            sess.commit()
            sess.close()
            # 再跑 init_db，应清理孤儿并重置 status
            dm.init_db()
            sess = dm.SessionLocal()
            stuck = sess.query(dm.AgentConversation).filter_by(status="running").count()
            orphans = sess.query(dm.ModelLocation).filter_by(model_id=999).count()
            sess.close()
            self.assertEqual(stuck, 0)
            self.assertEqual(orphans, 0)
        finally:
            if old_url is None:
                os.environ.pop("LIUGUANG_DATABASE_URL", None)
            else:
                os.environ["LIUGUANG_DATABASE_URL"] = old_url
            os.environ.pop("LIUGUANG_ALLOW_DB_CREATE", None)
            if os.path.exists(db_file):
                os.unlink(db_file)


if __name__ == "__main__":
    unittest.main()
