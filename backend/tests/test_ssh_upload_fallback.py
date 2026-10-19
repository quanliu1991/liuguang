"""SSH upload_content 的 SFTP→exec 降级测试。

背景：部分新机器 sshd 未配置 Subsystem sftp，open_sftp() 直接
Channel closed。upload_content 需要降级为 exec + base64 写入，
否则部署 YAML 上传全挂。
"""
import unittest
from unittest.mock import MagicMock, patch

from services.ssh_service import SSHService


def _make_service_with_dead_sftp():
    """构造 SSHService 实例：不真实连接，SFTP 通道抛 Channel closed。"""
    with patch.object(SSHService, "_connect"):
        svc = SSHService(host="fake", username="root")
    svc.client = MagicMock()
    svc.client.open_sftp.side_effect = Exception("Channel closed.")
    return svc


class UploadContentFallbackTest(unittest.TestCase):
    def test_sftp_dead_falls_back_to_exec_write(self):
        svc = _make_service_with_dead_sftp()
        svc.exec_command = MagicMock(return_value=(0, "", ""))
        svc.upload_content("hello: world\n", "/tmp/deploy_chat.yaml")
        # exec 兜底被调用，命令含 base64 解码与目标路径
        svc.exec_command.assert_called_once()
        cmd = svc.exec_command.call_args[0][0]
        self.assertIn("base64 -d", cmd)
        self.assertIn("/tmp/deploy_chat.yaml", cmd)

    def test_exec_fallback_failure_raises(self):
        svc = _make_service_with_dead_sftp()
        svc.exec_command = MagicMock(return_value=(1, "", "bash: line 1: something wrong"))
        with self.assertRaises(RuntimeError) as ctx:
            svc.upload_content("x", "/tmp/a.yaml")
        self.assertIn("exec 兜底写入失败", str(ctx.exception))

    def test_sftp_ok_uses_sftp(self):
        with patch.object(SSHService, "_connect"):
            svc = SSHService(host="fake", username="root")
        svc.client = MagicMock()
        sftp = MagicMock()
        svc.client.open_sftp.return_value = sftp
        svc.exec_command = MagicMock()
        svc.upload_content("content", "/tmp/x.yaml")
        sftp.open.assert_called_once()
        svc.exec_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
