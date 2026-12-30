"""进程重启时只把中断的部署中记录标失败，生命周期 starting 保持不动。"""
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, Model, Server
from services.deploy_service import mark_interrupted_pending_failed


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


class StartupPendingTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.srv = Server(name="s", ip="1.1.1.1", ssh_user="root")
        self.model = Model(name="qwen", path="/m/qwen")
        self.db.add_all([self.srv, self.model])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _add(self, name, status):
        d = Deployment(
            service_name=name, server_id=self.srv.id, model_id=self.model.id,
            image="vllm:latest", port=18000, gpus="0", status=status,
            yaml_content="{}",
        )
        self.db.add(d)
        self.db.commit()
        self.db.refresh(d)
        return d

    def test_pending_becomes_failed_starting_stays(self):
        pending = self._add("svc-pending", "pending")
        starting = self._add("svc-starting", "starting")
        n = mark_interrupted_pending_failed(self.db)
        self.db.refresh(pending)
        self.db.refresh(starting)
        self.assertEqual(n, 1)
        self.assertEqual(pending.status, "failed")
        self.assertEqual(starting.status, "starting")
