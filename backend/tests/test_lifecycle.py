"""deployment_lifecycle_service 单测：动作校验、容器状态分支与状态回写。"""
import unittest
from unittest import mock

from services.deployment_lifecycle_service import (
    LifecycleError,
    control_deployment,
    recover_status_after_lifecycle_error,
)


def _make_db():
    """内存库 + Deployment/Server 最小记录。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database.models import Base, Deployment, Server, Model

    engine = create_engine("sqlite://")
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    db.add(Server(id=1, name="s1", ip="10.0.0.1", ssh_user="root", ssh_port=22))
    db.add(Model(id=1, name="m", size="1", gpu_required=1))
    db.commit()
    db.add(Deployment(
        id=10, service_name="svc-a", server_id=1, model_id=1,
        image="vllm:latest", port=18000, gpus="0", status="running",
    ))
    db.commit()
    return db


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.db = _make_db()

    def _ssh_mock(self, inspect_state):
        ssh = mock.MagicMock()
        # _container_state 用 inspect -f {{.State.Status}}
        ssh.exec_command.return_value = (0, inspect_state, "")
        return ssh

    def test_invalid_action_rejected(self):
        with self.assertRaises(LifecycleError):
            control_deployment(self.db, 10, "pause")

    def test_unknown_deploy_rejected(self):
        with self.assertRaises(LifecycleError):
            control_deployment(self.db, 999, "stop")

    @mock.patch("services.deployment_lifecycle_service._write_back_status")
    @mock.patch("services.deployment_lifecycle_service.SSHService")
    def test_stop_running_container(self, ssh_cls, write_back):
        ssh_cls.return_value = self._ssh_mock("running")
        # 第二次 exec（docker stop）成功，第三次 inspect 返回 exited
        ssh_cls.return_value.exec_command.side_effect = [
            (0, "running", ""),   # 状态查询
            (0, "", ""),          # docker stop
            (0, "exited", ""),    # 停后状态
        ]
        out = control_deployment(self.db, 10, "stop")
        self.assertEqual(out["container_state"], "exited")
        write_back.assert_called_once_with(10, running=False)

    @mock.patch("services.deployment_lifecycle_service._write_back_status")
    @mock.patch("services.deployment_lifecycle_service.SSHService")
    def test_start_exited_container(self, ssh_cls, write_back):
        ssh_cls.return_value.exec_command.side_effect = [
            (0, "exited", ""),    # 状态查询
            (0, "", ""),          # docker start
            (0, "running", ""),   # 启动后状态
        ]
        out = control_deployment(self.db, 10, "start")
        self.assertEqual(out["container_state"], "running")
        write_back.assert_called_once_with(10, running=True)

    @mock.patch("services.deployment_lifecycle_service._write_back_status")
    @mock.patch("services.deployment_lifecycle_service.SSHService")
    def test_start_idempotent_when_running(self, ssh_cls, write_back):
        ssh_cls.return_value.exec_command.side_effect = [
            (0, "running", ""),   # 状态查询：已在运行
        ]
        out = control_deployment(self.db, 10, "start")
        self.assertEqual(out["container_state"], "running")
        # 只有一次 SSH 查询，没发 docker start
        self.assertEqual(ssh_cls.return_value.exec_command.call_count, 1)
        write_back.assert_called_once_with(10, running=True)

    @mock.patch("services.deployment_lifecycle_service.SSHService")
    def test_missing_container_raises(self, ssh_cls):
        ssh_cls.return_value.exec_command.return_value = (1, "", "No such object")
        with self.assertRaises(LifecycleError) as ctx:
            control_deployment(self.db, 10, "stop")
        self.assertIn("不存在", str(ctx.exception))

    def test_recover_keeps_running_when_container_still_up(self):
        from database.models import Deployment
        row = self.db.query(Deployment).filter_by(id=10).one()
        row.status = "running"
        self.db.commit()
        recover_status_after_lifecycle_error(self.db, 10, container_state="running")
        self.db.refresh(row)
        self.assertEqual(row.status, "running")

    def test_recover_marks_stopped_when_container_exited(self):
        from database.models import Deployment
        row = self.db.query(Deployment).filter_by(id=10).one()
        recover_status_after_lifecycle_error(self.db, 10, container_state="exited")
        self.db.refresh(row)
        self.assertEqual(row.status, "stopped")


if __name__ == "__main__":
    unittest.main()
