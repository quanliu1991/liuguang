"""残留部署自动清理回归测试。

默认阈值 2：第一轮确认缺失 → 标 stopped + missing_count=1；第二轮仍缺失 → 删除。
设 LIUGUANG_AUTOCLEAN_MISSING_THRESHOLD=1 可恢复「确认即删」。
inspect 异常本轮跳过；Running 空闲卡保留。
"""
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base, Deployment, Model, Server
from services.container_scan_service import _cleanup_missing_deployments


def _make_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _make_deploy(db, srv_id: int, model_id: int, name: str,
                 from_source: str = "scanned", missing: int = 0) -> Deployment:
    d = Deployment(
        service_name=name, server_id=srv_id, model_id=model_id,
        image="vllm:latest", port=18000, gpus="0", status="running",
        yaml_content="{}", from_source=from_source, missing_count=missing,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


class CleanupMissingDeploymentsTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()
        self.srv = Server(name="s", ip="1.1.1.1", ssh_user="root")
        self.model = Model(name="qwen", path="/m/qwen")
        self.db.add_all([self.srv, self.model])
        self.db.commit()
        self.db.refresh(self.srv)
        self.db.refresh(self.model)

    def tearDown(self):
        self.db.close()

    def test_exited_container_clears_stale_healthy(self):
        """容器已经不在，健康列不能继续显示上一次探测的「健康」。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-down")
        dep.health_status = "healthy"
        dep.health_reachability = "external"
        self.db.commit()
        _cleanup_missing_deployments(self.db, self.srv, set())
        self.db.refresh(dep)
        self.assertEqual(dep.status, "stopped")
        self.assertEqual(dep.health_status, "unknown")
        self.assertEqual(dep.health_reachability, "unknown")

    def test_running_container_resets_missing_count(self):
        """容器存在 → 既有 missing_count 清零，记录保留。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-a", missing=2)
        out = _cleanup_missing_deployments(self.db, self.srv, {"svc-a"})
        self.db.refresh(dep)
        self.assertEqual(out, {"removed": 0, "marked_stopped": 0})
        self.assertEqual(dep.missing_count, 0)
        self.assertEqual(dep.status, "running")

    def test_missing_container_two_rounds_to_removal(self):
        """默认阈值 2：第一轮标 stopped，第二轮确认缺失后删除。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-b")
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("LIUGUANG_AUTOCLEAN_MISSING_THRESHOLD", None)
            os.environ.pop("LIUGUANG_SNAPSHOT_ON_DELETE", None)
            with mock.patch(
                "services.container_scan_service.save_snapshot",
                return_value=mock.MagicMock(id=77),
            ) as m_snap:
                out1 = _cleanup_missing_deployments(self.db, self.srv, set())
                self.db.refresh(dep)
                self.assertEqual(out1["removed"], 0)
                self.assertEqual(out1["marked_stopped"], 1)
                self.assertEqual(dep.status, "stopped")
                self.assertEqual(dep.missing_count, 1)
                self.assertEqual(m_snap.call_count, 0)
                out2 = _cleanup_missing_deployments(self.db, self.srv, set())
        self.assertEqual(out2["removed"], 1)
        self.assertEqual(m_snap.call_count, 1)
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-b").count(), 0)

    def test_threshold_1_removes_immediately(self):
        """阈值 1（确认即删，v0.0.2 行为）：单轮即删除。"""
        _make_deploy(self.db, self.srv.id, self.model.id, "svc-c")
        with mock.patch.dict(
            "os.environ", {"LIUGUANG_AUTOCLEAN_MISSING_THRESHOLD": "1"}, clear=False,
        ):
            with mock.patch(
                "services.container_scan_service.save_snapshot",
                return_value=mock.MagicMock(id=99),
            ) as m_snap:
                out = _cleanup_missing_deployments(self.db, self.srv, set())
        self.assertEqual(out["removed"], 1)
        self.assertEqual(m_snap.call_count, 1)
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-c").count(), 0)

    def test_scanned_source_now_included(self):
        """修复核心回归：from_source='scanned'（写入值）必须被清理覆盖。

        旧代码过滤 from_source=='scan'（拼写不一致）→ 永不匹配，残留记录。
        """
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-d",
                           from_source="scanned")
        with mock.patch("services.container_scan_service.save_snapshot",
                        return_value=mock.MagicMock(id=66)):
            _cleanup_missing_deployments(self.db, self.srv, set())  # 第一轮：标 stopped
            out = _cleanup_missing_deployments(self.db, self.srv, set())  # 第二轮：删除
        self.assertEqual(out["removed"], 1)
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-d").count(), 0)

    def test_manual_source_also_cleaned(self):
        """manual/agent 来源的残留也走两阶段清理（之前完全不管）。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-e",
                           from_source="manual", missing=2)
        with mock.patch("services.container_scan_service.save_snapshot",
                        return_value=mock.MagicMock(id=88)):
            out = _cleanup_missing_deployments(self.db, self.srv, set())
        self.assertEqual(out["removed"], 1)
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-e").count(), 0)

    def test_pending_skipped(self):
        """pending 状态跳过（容器还没起来是正常的）。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-f")
        dep.status = "pending"
        self.db.commit()
        out = _cleanup_missing_deployments(self.db, self.srv, set())
        self.db.refresh(dep)
        self.assertEqual(out, {"removed": 0, "marked_stopped": 0})
        self.assertEqual(dep.status, "pending")  # 不变
        self.assertEqual(dep.missing_count, 0)

    def test_other_server_not_touched(self):
        """只清理当前服务器的部署，跨服务器同名不动。"""
        other_srv = Server(name="s2", ip="2.2.2.2", ssh_user="root")
        self.db.add(other_srv)
        self.db.commit()
        self.db.refresh(other_srv)
        dep_other = _make_deploy(self.db, other_srv.id, self.model.id, "svc-g")
        _cleanup_missing_deployments(self.db, self.srv, set())  # 扫 s 这台
        self.db.refresh(dep_other)
        # 其他服务器的部署不受影响
        self.assertEqual(dep_other.status, "running")
        self.assertEqual(dep_other.missing_count, 0)

    def test_inspect_running_not_in_gpu_map_is_kept(self):
        """GPU 进程没看到，但 docker inspect 仍 Running（空闲卡）→ 不算缺失。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-idle", missing=2)
        ssh = mock.MagicMock()
        ssh.inspect_container.return_value = {"running": True, "status": "running"}
        out = _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.db.refresh(dep)
        self.assertEqual(out, {"removed": 0, "marked_stopped": 0})
        self.assertEqual(dep.status, "running")
        self.assertEqual(dep.missing_count, 0)

    def test_inspect_exited_is_kept_as_stopped(self):
        """docker inspect 返回 Exited（容器仍在）→ 用户停止的服务：
        标 stopped 但保留记录，绝不自动删除（v0.0.8 stop 功能配套）。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-exited")
        ssh = mock.MagicMock()
        ssh.inspect_container.return_value = {"running": False, "status": "exited"}
        out = _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.assertEqual(out["marked_stopped"], 1)  # 首轮标记
        self.assertEqual(out["removed"], 0)
        for _ in range(2):  # 后续轮：不再重复标记，也绝不删除
            out = _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
            self.assertEqual(out["marked_stopped"], 0)
            self.assertEqual(out["removed"], 0)
        self.db.refresh(dep)
        self.assertEqual(dep.status, "stopped")
        self.assertEqual(dep.missing_count, 0)
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-exited").count(), 1)

    def test_containerd_container_confirmed_alive_via_crictl(self):
        """P1 回归：containerd/K8s 容器不在 docker ps 里，docker inspect 找不到
        （返回 None），crictl 确认 Running → 不得误删。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "k8s-svc")
        ssh = mock.MagicMock()
        ssh.inspect_container.return_value = None  # docker inspect 找不到
        # crictl ps 确认 Running：exec_command 返回 (0, "<container-id>", "")
        ssh.exec_command.return_value = (0, "abc123def456", "")
        out = _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.db.refresh(dep)
        self.assertEqual(out["removed"], 0)
        self.assertEqual(dep.status, "running")
        self.assertEqual(dep.missing_count, 0)

    def test_inspect_exception_skips_this_round(self):
        """inspect 抛错（SSH 抖动）→ 本轮不删，避免误杀。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-flaky")
        ssh = mock.MagicMock()
        ssh.inspect_container.side_effect = RuntimeError("ssh timeout")
        out = _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.db.refresh(dep)
        self.assertEqual(out["removed"], 0)
        self.assertEqual(dep.status, "running")
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-flaky").count(), 1)

    def test_starting_alive_container_becomes_running(self):
        """生命周期 starting 且容器已在跑 → 恢复 running，列表不再卡在启动中。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-starting")
        dep.status = "starting"
        self.db.commit()
        ssh = mock.MagicMock()
        ssh.inspect_container.return_value = {"running": True, "status": "running"}
        _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.db.refresh(dep)
        self.assertEqual(dep.status, "running")

    def test_alive_container_revives_failed_record(self):
        """启动清理把中断部署标 failed 后，容器仍在跑 → 本轮恢复 running。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-revive")
        dep.status = "failed"
        self.db.commit()
        ssh = mock.MagicMock()
        ssh.inspect_container.return_value = {"running": True, "status": "running"}
        _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.db.refresh(dep)
        self.assertEqual(dep.status, "running")


if __name__ == "__main__":
    unittest.main()
