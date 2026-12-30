"""deployment_lifecycle_service 单测。

SSH 不可 mock 掉整个 SSHService（服务内部直接构造），这里 mock
SSHService 类与 SessionLocal，覆盖：
- 校验失败（部署/服务器不存在、非法 action）
- stop/start/restart 的命令拼接与状态回写
- 容器不存在时的报错
- exited 容器 stop 的幂等路径
"""
import sys
import os
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.deployment_lifecycle_service import (  # noqa: E402
    control_deployment,
    LifecycleError,
)


def _mk_deploy_row(deploy_id=7, service_name="svc-a", server_id=3):
    row = types.SimpleNamespace(
        id=deploy_id, service_name=service_name, server_id=server_id,
        status="running", health_status="healthy", health_reachability="external",
        port=34001, protocol="https",
    )
    return row


class _FakeDB:
    """够用的 DB 替身：query(Model).filter().first() 按模型类型路由到预设对象。"""

    def __init__(self, deploy=None, server=None):
        self._deploy = deploy
        self._server = server
        self._current = None

    def query(self, model):
        name = getattr(model, "__name__", str(model))
        self._current = "deploy" if name == "Deployment" else "server"
        return self

    def filter(self, *a, **k):
        return self

    def first(self):
        return self._deploy if self._current == "deploy" else self._server


class LifecycleTestBase(unittest.TestCase):
    def setUp(self):
        self.deploy = _mk_deploy_row()
        self.server = types.SimpleNamespace(id=3, ip="1.2.3.4", ssh_user="root",
                                            ssh_key=None, ssh_port=22, name="s1")
        self.db = _FakeDB(self.deploy, self.server)

        # mock SessionLocal（_write_back_status 用独立 session，函数内 import）
        patcher = patch("database.models.SessionLocal")
        session_local_mock = patcher.start()
        fake_session = MagicMock()
        fake_session.query.return_value.filter.return_value.first.return_value = self.deploy
        session_local_mock.return_value = fake_session
        self.addCleanup(patcher.stop)

        self.ssh_patcher = patch("services.deployment_lifecycle_service.SSHService")
        self.ssh_cls = self.ssh_patcher.start()
        self.ssh = MagicMock()
        self.ssh_cls.return_value = self.ssh
        self.addCleanup(self.ssh_patcher.stop)

        # 默认 inspect 返回 running
        self.ssh.exec_command.return_value = (0, "running\n", "")

        # 启动/重启会登记 Prometheus；测试不能改真实配置或重启容器
        self.prom_patcher = patch(
            "services.deployment_lifecycle_service.register_model_target"
        )
        self.register_target = self.prom_patcher.start()
        self.addCleanup(self.prom_patcher.stop)


class ValidationTest(LifecycleTestBase):
    def test_invalid_action(self):
        with self.assertRaises(LifecycleError):
            control_deployment(self.db, 7, "pause")

    def test_deploy_not_found(self):
        empty_db = _FakeDB()  # 查 Deployment 返回 None
        with self.assertRaises(LifecycleError):
            control_deployment(empty_db, 999, "stop")
    def test_container_missing(self):
        # inspect 返回非 0 -> 容器不存在
        self.ssh.exec_command.return_value = (1, "", "Error: No such object")
        with self.assertRaises(LifecycleError) as ctx:
            control_deployment(self.db, 7, "stop")
        self.assertIn("不存在", str(ctx.exception))


class StopTest(LifecycleTestBase):
    def test_stop_running_container(self):
        calls = []
        states = iter(["running", "exited"])

        def exec_side_effect(cmd, timeout=None):
            calls.append(cmd)
            if "inspect -f" in cmd:
                return (0, next(states) + "\n", "")
            return (0, "", "")

        self.ssh.exec_command.side_effect = exec_side_effect
        result = control_deployment(self.db, 7, "stop")
        self.assertIn("docker stop -t 30 svc-a", calls)
        self.assertEqual(result["container_state"], "exited")
        self.assertEqual(result["status"], "stopped")
        self.register_target.assert_not_called()
        # 状态回写：stopped
        self.assertEqual(self.deploy.status, "stopped")

    def test_stop_exited_container_idempotent(self):
        states = iter(["exited", "exited"])

        def exec_side_effect(cmd, timeout=None):
            if "inspect -f" in cmd:
                return (0, next(states) + "\n", "")
            return (0, "", "")

        self.ssh.exec_command.side_effect = exec_side_effect
        result = control_deployment(self.db, 7, "stop")
        self.assertEqual(result["container_state"], "exited")
        # 幂等路径不应执行 docker stop，所有调用都是 inspect
        for call in self.ssh.exec_command.call_args_list:
            self.assertIn("inspect", call.args[0])


class StartRestartTest(LifecycleTestBase):
    def test_restart_command(self):
        calls = []
        states = iter(["running", "running", "running"])

        def exec_side_effect(cmd, timeout=None):
            calls.append(cmd)
            if "inspect -f" in cmd:
                return (0, next(states) + "\n", "")
            return (0, "", "")

        self.ssh.exec_command.side_effect = exec_side_effect
        result = control_deployment(self.db, 7, "restart")
        self.assertIn("docker restart -t 30 svc-a", calls)
        self.assertEqual(result["container_state"], "running")
        self.assertEqual(result["status"], "starting")  # 与部署中 pending 区分
        self.register_target.assert_called_once_with("1.2.3.4", 34001, "https")

    def test_start_running_idempotent(self):
        calls = []

        def exec_side_effect(cmd, timeout=None):
            calls.append(cmd)
            return (0, "running\n", "")

        self.ssh.exec_command.side_effect = exec_side_effect
        result = control_deployment(self.db, 7, "start")
        self.assertEqual(result["container_state"], "running")
        # 不应执行 docker start
        for call in self.ssh.exec_command.call_args_list:
            self.assertNotIn("docker start", call.args[0])
        self.register_target.assert_called_once_with("1.2.3.4", 34001, "https")


class EventBusTest(LifecycleTestBase):
    def test_stop_emits_event(self):
        from services import event_bus

        events = []
        sub_id, buf = event_bus.subscribe()
        try:
            states = iter(["running", "exited"])

            def exec_side_effect(cmd, timeout=None):
                if "inspect -f" in cmd:
                    return (0, next(states) + "\n", "")
                return (0, "", "")

            self.ssh.exec_command.side_effect = exec_side_effect
            control_deployment(self.db, 7, "stop")
            while buf:
                events.append(buf.popleft())
        finally:
            event_bus.unsubscribe(sub_id)
        self.assertTrue(any('"deployment.status"' in e and '"stopped"' in e for e in events))


if __name__ == "__main__":
    unittest.main()
