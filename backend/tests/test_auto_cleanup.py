"""残留部署自动清理（_cleanup_missing_deployments）回归测试。

背景（2026-09-17 用户反馈）：
部署 18/20/21 status=running 但容器已 Exited 多小时，平台不清理。三个根因：
1. 清理过滤器写 `from_source == 'scan'`，但代码实际写入 'scanned' → 永不匹配
2. 清理只针对 'scan' 来源，manual/agent 残留不处理
3. 无 missing_count 跟踪，单次扫描失败（SSH 抖动）就可能误删

修复：
- 修正 from_source 判断（直接对全部非 pending 部署生效）
- Deployment 新增 missing_count 列
- 两阶段策略：missing → status='stopped' + count+1；count>=阈值(默认3)
  → 自动落库方案 + 删除记录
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

    def test_running_container_resets_missing_count(self):
        """容器存在 → 既有 missing_count 清零，记录保留。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-a", missing=2)
        out = _cleanup_missing_deployments(self.db, self.srv, {"svc-a"})
        self.db.refresh(dep)
        self.assertEqual(out, {"removed": 0, "marked_stopped": 0})
        self.assertEqual(dep.missing_count, 0)
        self.assertEqual(dep.status, "running")

    def test_missing_container_marks_stopped_and_increments(self):
        """容器不存在 → status='stopped' + missing_count+1，记录保留。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-b")
        out = _cleanup_missing_deployments(self.db, self.srv, set())
        self.db.refresh(dep)
        self.assertEqual(out["marked_stopped"], 1)
        self.assertEqual(out["removed"], 0)
        self.assertEqual(dep.status, "stopped")
        self.assertEqual(dep.missing_count, 1)

    def test_removed_after_threshold_reached(self):
        """missing_count 达到阈值（默认 3）→ 自动落库方案 + 删除记录。"""
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("LIUGUANG_AUTOCLEAN_MISSING_THRESHOLD", None)
            os.environ.pop("LIUGUANG_SNAPSHOT_ON_DELETE", None)
            # missing_count=2，本次扫描 +1 = 3 → 删除
            _make_deploy(self.db, self.srv.id, self.model.id, "svc-c", missing=2)
            with mock.patch(
                "services.container_scan_service.save_snapshot",
                return_value=mock.MagicMock(id=99),
            ) as m_snap:
                out = _cleanup_missing_deployments(self.db, self.srv, set())
        self.assertEqual(out["removed"], 1)
        self.assertEqual(m_snap.call_count, 1)
        # 记录被删除
        self.assertEqual(self.db.query(Deployment).filter_by(service_name="svc-c").count(), 0)

    def test_scanned_source_now_included(self):
        """修复核心回归：from_source='scanned'（写入值）必须被清理覆盖。

        旧代码过滤 from_source=='scan'（拼写不一致）→ 永不匹配，残留记录。
        """
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-d",
                           from_source="scanned")
        out = _cleanup_missing_deployments(self.db, self.srv, set())
        self.db.refresh(dep)
        # 第 1 个周期：标记 stopped，不删除
        self.assertEqual(out["marked_stopped"], 1)
        self.assertEqual(dep.status, "stopped")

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

    def test_inspect_exited_counts_as_missing(self):
        """docker inspect 返回 Exited → 计为缺失，status=stopped。"""
        dep = _make_deploy(self.db, self.srv.id, self.model.id, "svc-exited")
        ssh = mock.MagicMock()
        ssh.inspect_container.return_value = {"running": False, "status": "exited"}
        out = _cleanup_missing_deployments(self.db, self.srv, set(), ssh=ssh)
        self.db.refresh(dep)
        self.assertEqual(out["marked_stopped"], 1)
        self.assertEqual(dep.status, "stopped")
        self.assertEqual(dep.missing_count, 1)


if __name__ == "__main__":
    unittest.main()
