"""健康状态自动探测调度器（HealthProbeScheduler）单元测试。

覆盖：
- 目标筛选：pending / 无端口不参与；internal 会再探，外部探通后改为 external
- 结果分级落库：healthy/auth_failed/带 HTTP 码的 unhealthy 写库；
  超时和连接层失败（status_code=0）不写成失败，并清掉旧的超时/异常
- 探通的协议回写到 deployment.protocol
- 状态未变化不重复写
"""
import asyncio
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, Model, Server
from services import health_probe_scheduler as hps
from services.health_probe_scheduler import HealthProbeScheduler, AUTO_PROBE_TIMEOUT_SECONDS


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _make_deploy(db, srv_id, model_id, name, *, status="running", port=18000,
                 reachability="unknown") -> int:
    d = Deployment(
        service_name=name, server_id=srv_id, model_id=model_id,
        image="vllm:latest", port=port, gpus="0", status=status,
        yaml_content="{}", from_source="scanned",
        health_reachability=reachability,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d.id


class HealthProbeSchedulerTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.srv = Server(name="srv", ip="10.0.0.1", ssh_user="root")
        self.model = Model(name="qwen", path="/m/qwen")
        self.db.add_all([self.srv, self.model])
        self.db.commit()
        self.db.refresh(self.srv)
        self.db.refresh(self.model)
        self.srv_id = self.srv.id
        self.model_id = self.model.id
        self.scheduler = HealthProbeScheduler(interval=300)

    def tearDown(self):
        self.db.close()

    def _run_round(self, responses: dict[int, dict]):
        """responses: deploy_id -> run_health_check 风格返回 dict。

        未覆盖的 deploy_id（被筛掉的对象）绝不会被调用。
        """
        async def fake_runner(target: dict) -> dict:
            return responses[target["id"]]

        # SessionLocal 指向测试库（_load_targets 与落库两处都要替换）
        with mock.patch.object(hps, "SessionLocal", return_value=self.db):
            return asyncio.run(self.scheduler._run_round(probe_runner=fake_runner))

    def test_target_filtering(self):
        """pending / 无端口 不探测；标成仅内部可达的会再探，外部探通后改为 external。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-ok")
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-pending", status="pending")
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-starting", status="starting")
        internal_id = _make_deploy(self.db, self.srv_id, self.model_id, "svc-internal", reachability="internal")
        internal = self.db.query(Deployment).filter_by(id=internal_id).one()
        internal.health_status = "healthy"
        self.db.commit()
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-noport", port=0)
        stopped_id = _make_deploy(self.db, self.srv_id, self.model_id, "svc-stopped", status="stopped")
        stopped = self.db.query(Deployment).filter_by(id=stopped_id).first()
        stopped.health_status = "healthy"
        self.db.commit()

        seen_ids = []
        async def spy_runner(target):
            seen_ids.append(target["id"])
            return {"status": "healthy", "status_code": 200}

        with mock.patch.object(hps, "SessionLocal", return_value=self.db):
            asyncio.run(self.scheduler._run_round(probe_runner=spy_runner))

        rows = self.db.query(Deployment).all()
        ok_id = next(r.id for r in rows if r.service_name == "svc-ok")
        self.assertEqual(sorted(seen_ids), sorted([ok_id, internal_id]))
        stopped = self.db.query(Deployment).filter_by(service_name="svc-stopped").one()
        self.assertEqual(stopped.health_status, "healthy")  # 探测不负责改写，但也不再把它标回健康
        dep = self.db.query(Deployment).filter_by(id=ok_id).first()
        self.assertEqual(dep.health_status, "healthy")
        self.assertEqual(dep.health_reachability, "external")
        internal = self.db.query(Deployment).filter_by(id=internal_id).one()
        self.assertEqual(internal.health_status, "healthy")
        self.assertEqual(internal.health_reachability, "external")

    def test_internal_kept_when_external_probe_fails(self):
        """外部仍然连不上时，不把「健康（仅内部可达）」改成未检测。"""
        dep_id = _make_deploy(self.db, self.srv_id, self.model_id, "svc-internal", reachability="internal")
        dep = self.db.query(Deployment).filter_by(id=dep_id).one()
        dep.health_status = "healthy"
        self.db.commit()

        self._run_round({dep_id: {"status": "timeout", "status_code": 0}})
        dep = self.db.query(Deployment).filter_by(id=dep_id).one()
        self.assertEqual(dep.health_status, "healthy")
        self.assertEqual(dep.health_reachability, "internal")

    def test_result_classification(self):
        """确定性 HTTP 结果落库；超时和连接失败不写成失败，并清掉旧值。"""
        id_healthy = _make_deploy(self.db, self.srv_id, self.model_id, "svc-healthy")
        id_auth = _make_deploy(self.db, self.srv_id, self.model_id, "svc-auth")
        id_timeout = _make_deploy(self.db, self.srv_id, self.model_id, "svc-timeout")
        id_http500 = _make_deploy(self.db, self.srv_id, self.model_id, "svc-http500")
        id_connfail = _make_deploy(self.db, self.srv_id, self.model_id, "svc-connfail")
        for dep_id, health in ((id_timeout, "timeout"), (id_connfail, "unhealthy")):
            row = self.db.query(Deployment).filter_by(id=dep_id).one()
            row.health_status = health
            row.health_reachability = "unknown"
        self.db.commit()

        updates = self._run_round({
            id_healthy: {"status": "healthy", "status_code": 200, "protocol": "https"},
            id_auth: {"status": "auth_failed", "status_code": 401, "protocol": "https"},
            id_timeout: {"status": "timeout", "status_code": 0},
            id_http500: {"status": "unhealthy", "status_code": 500, "protocol": "http"},
            id_connfail: {"status": "unhealthy", "status_code": 0},
        })

        self.assertEqual(updates[id_healthy], ("healthy", "external"))
        self.assertEqual(updates[id_auth], ("auth_failed", "external"))
        self.assertNotIn(id_timeout, updates)
        self.assertEqual(updates[id_http500], ("unhealthy", "external"))
        self.assertNotIn(id_connfail, updates)

        healthy = self.db.query(Deployment).filter_by(id=id_healthy).one()
        self.assertEqual(healthy.protocol, "https")
        auth = self.db.query(Deployment).filter_by(id=id_auth).one()
        self.assertEqual(auth.health_status, "auth_failed")
        self.assertEqual(auth.protocol, "https")
        timed = self.db.query(Deployment).filter_by(id=id_timeout).one()
        self.assertEqual(timed.health_status, "unknown")
        self.assertEqual(timed.health_reachability, "unknown")
        failed = self.db.query(Deployment).filter_by(id=id_connfail).one()
        self.assertEqual(failed.health_status, "unknown")

    def test_empty_key_retries_same_image_key(self):
        """没存密钥时 401 不直接判认证失败，同镜像已有密钥探通则写成健康。"""
        src_id = _make_deploy(self.db, self.srv_id, self.model_id, "hn-chat-src")
        dst_id = _make_deploy(self.db, self.srv_id, self.model_id, "hn-chat-dst")
        other_id = _make_deploy(self.db, self.srv_id, self.model_id, "other-image")
        src = self.db.query(Deployment).filter_by(id=src_id).one()
        dst = self.db.query(Deployment).filter_by(id=dst_id).one()
        other = self.db.query(Deployment).filter_by(id=other_id).one()
        src.image = "hb-serve-chat:1"
        src.api_key = "shared-secret"
        dst.image = "hb-serve-chat:1"
        dst.api_key = ""
        dst.health_status = "auth_failed"
        other.image = "vllm:other"
        other.api_key = ""
        other.health_status = "unknown"
        self.db.commit()

        async def fake_check(**kwargs):
            if kwargs.get("api_key") == "shared-secret":
                return {"status": "healthy", "status_code": 200, "protocol": "https"}
            return {"status": "auth_failed", "status_code": 401, "protocol": "https"}

        with mock.patch.object(hps, "SessionLocal", return_value=self.db), \
             mock.patch("services.service_probe_service.run_lightweight_health_check", side_effect=fake_check):
            asyncio.run(self.scheduler._run_round())

        dst = self.db.query(Deployment).filter_by(id=dst_id).one()
        self.assertEqual(dst.health_status, "healthy")
        self.assertEqual(dst.health_reachability, "external")
        self.assertEqual(dst.api_key, "shared-secret")
        other = self.db.query(Deployment).filter_by(id=other_id).one()
        self.assertEqual(other.health_status, "auth_failed")
        self.assertEqual(other.api_key or "", "")

    def test_no_write_when_unchanged(self):
        """状态与库中一致时不算更新（updates 仍返回，DB 值不变）。"""
        dep_id = _make_deploy(self.db, self.srv_id, self.model_id, "svc-stable")
        dep = self.db.query(Deployment).filter_by(id=dep_id).first()
        dep.health_status = "healthy"
        dep.health_reachability = "external"
        self.db.commit()

        before = (dep.health_status, dep.health_reachability)
        self._run_round({dep_id: {"status": "healthy", "status_code": 200}})
        after = (
            self.db.query(Deployment).filter_by(id=dep_id).first()
        )
        self.assertEqual((after.health_status, after.health_reachability), before)

    def test_auto_probe_timeout_covers_protocol_and_post_fallback(self):
        """单次 GET 已是 15s；协议回退 + POST 回退需要更长总超时。"""
        self.assertGreaterEqual(AUTO_PROBE_TIMEOUT_SECONDS, 60)
        self.assertGreaterEqual(self.scheduler.probe_timeout, AUTO_PROBE_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
