"""inspect / nvidia-smi 失败必须与「容器不存在 / 卡上无进程」区分开。"""
import unittest
from unittest.mock import MagicMock, patch

from services.ssh_service import SSHService


def _svc():
    with patch.object(SSHService, "_connect"):
        svc = SSHService(host="fake", username="root")
    svc.client = MagicMock()
    return svc


class InspectContainerErrorTest(unittest.TestCase):
    def test_missing_container_returns_none(self):
        svc = _svc()
        svc.exec_command = MagicMock(
            return_value=(1, "", "Error: No such object: svc-gone")
        )
        self.assertIsNone(svc.inspect_container("svc-gone"))

    def test_ssh_timeout_raises_instead_of_none(self):
        svc = _svc()
        svc.exec_command = MagicMock(side_effect=TimeoutError("远程命令超时"))
        with self.assertRaises(TimeoutError):
            svc.inspect_container("svc-a")

    def test_docker_daemon_error_raises_instead_of_none(self):
        svc = _svc()
        svc.exec_command = MagicMock(
            return_value=(1, "", "Cannot connect to the Docker daemon")
        )
        with self.assertRaises(RuntimeError):
            svc.inspect_container("svc-a")


class GpuProcessesErrorTest(unittest.TestCase):
    def test_exception_returns_none_not_empty_list(self):
        svc = _svc()
        svc.exec_command = MagicMock(side_effect=TimeoutError("nvidia-smi timeout"))
        self.assertIsNone(svc.get_gpu_processes())
