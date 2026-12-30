"""部署端口心跳监视（DeployWatchService）单元测试。

覆盖核心逻辑：
- 基线轮（第一轮）不触发深扫
- 端口状态翻转 → 对该服务器触发一次单机深扫（missing_threshold=1）
- 状态未变 → 不深扫
- 防抖窗口内重复翻转 → 跳过深扫
- pending / internal 可达性 / 无端口的部署不参与心跳
"""
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, Model, Server
from services import deploy_watch_service
from services.deploy_watch_service import DeployWatchService


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _make_deploy(db, srv_id: int, model_id: int, name, *, status="running", port=18000,
                 reachability="external") -> Deployment:
    d = Deployment(
        service_name=name, server_id=srv_id, model_id=model_id,
        image="vllm:latest", port=port, gpus="0", status=status,
        yaml_content="{}", from_source="scanned",
        health_reachability=reachability,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


class DeployWatchServiceTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.srv = Server(name="srv", ip="10.0.0.1", ssh_user="root")
        self.model = Model(name="qwen", path="/m/qwen")
        self.db.add_all([self.srv, self.model])
        self.db.commit()
        self.db.refresh(self.srv)
        self.db.refresh(self.model)
        # _run_once 的 finally 会 close session（实例 expire），
        # 断言要用的 id 先存成纯 int
        self.srv_id = self.srv.id
        self.model_id = self.model.id
        self.watcher = DeployWatchService(interval=30, cooldown=300, port_timeout=0.1)

    def tearDown(self):
        self.db.close()

    def _run_once(self, reachable: bool):
        """跑一轮心跳。返回 (scan_mock, captured_server_ids)。

        scan 用纯 MagicMock——不 wraps 真函数（真实扫描会走 SSH，
        且内部 commit/close 会把测试 session 里的实例 detach）。
        """
        captured: list[int] = []

        def _fake_scan(db, server, **kwargs):
            captured.append(server.id)
            return {"scanned": 0, "added": 0, "synced": 0, "skipped": 0,
                    "removed": 0, "errors": []}

        scan_mock = mock.MagicMock(side_effect=_fake_scan)
        with mock.patch.object(deploy_watch_service, "SessionLocal", return_value=self.db), \
             mock.patch.object(deploy_watch_service, "_tcp_reachable", return_value=reachable), \
             mock.patch.object(deploy_watch_service, "scan_server_containers", scan_mock):
            self.watcher._run_once()
        # _run_once 的 finally 会 close session；下一轮 setUp 里的对象还需可用，
        # 这里复用同一 session（close 后再 add/query 会自动重连 SQLite 内存库）
        return scan_mock, captured

    def test_baseline_round_does_not_scan(self):
        """第一轮只建基线，即使库状态与端口不一致也不深扫（交给启动全量扫描）。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-a")
        scan_mock, _ = self._run_once(reachable=False)
        scan_mock.assert_not_called()

    def test_state_flip_triggers_single_server_scan(self):
        """端口 通→不通 翻转 → 触发该服务器深扫，missing_threshold=1。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-a")
        self._run_once(reachable=True)   # 基线：通
        scan_mock, captured = self._run_once(reachable=False)  # 翻转：不通
        scan_mock.assert_called_once()
        self.assertEqual(captured, [self.srv_id])
        self.assertEqual(scan_mock.call_args.kwargs.get("missing_threshold"), 1)

    def test_stable_state_no_scan(self):
        """状态不变（连续两轮不通）→ 不深扫。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-a")
        self._run_once(reachable=False)  # 基线
        scan_mock, _ = self._run_once(reachable=False)  # 仍不通：无翻转
        scan_mock.assert_not_called()

    def test_cooldown_suppresses_repeat_scan(self):
        """防抖窗口内的第二次翻转 → 跳过深扫。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-a")
        self._run_once(reachable=True)    # 基线：通
        self._run_once(reachable=False)   # 翻转 1：深扫
        scan_mock, _ = self._run_once(reachable=True)  # 翻转 2：防抖窗口内
        scan_mock.assert_not_called()
        # 窗口过后即使没有新翻转，也要补扫被吞掉的那次变化
        self.watcher._last_scan_at[self.srv_id] = 0.0
        scan_mock, captured = self._run_once(reachable=True)
        scan_mock.assert_called_once()
        self.assertEqual(captured, [self.srv_id])

    def test_skipped_deployments_not_watched(self):
        """pending / internal / 无端口的部署不参与心跳，不触发深扫。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-pending", status="pending")
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-internal", reachability="internal")
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-noport", port=0)
        scan_mock, _ = self._run_once(reachable=False)  # 基线
        self.assertEqual(self.watcher._last_state, {})
        scan_mock, _ = self._run_once(reachable=False)
        scan_mock.assert_not_called()

    def test_starting_deployment_is_watched(self):
        """生命周期 starting 必须参与心跳，端口就绪后才能拉回 running。"""
        dep = _make_deploy(self.db, self.srv_id, self.model_id, "svc-starting", status="starting")
        self._run_once(reachable=False)  # 基线：启动中端口未通
        scan_mock, captured = self._run_once(reachable=True)  # 端口通 → 深扫
        scan_mock.assert_called_once()
        self.assertEqual(captured, [self.srv_id])
        self.assertIn(dep.id, self.watcher._last_state)

    def test_new_deploy_after_baseline_triggers_on_flip(self):
        """基线后新出现的部署：首轮无 prev 不触发，第二轮状态延续也不触发。"""
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-a")
        self._run_once(reachable=True)  # 基线
        _make_deploy(self.db, self.srv_id, self.model_id, "svc-new")
        scan_mock, _ = self._run_once(reachable=True)  # svc-new 首轮：prev=None 不触发
        scan_mock.assert_not_called()
        scan_mock, captured = self._run_once(reachable=False)  # 两个都翻转 → 深扫一次
        scan_mock.assert_called_once()
        self.assertEqual(captured, [self.srv_id])


if __name__ == "__main__":
    unittest.main()
