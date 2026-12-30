import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.digital_twin_service import _collect_server, _get_gpu_details


class DigitalTwinAuthTests(unittest.TestCase):
    @patch("services.digital_twin_service.SSHService", side_effect=RuntimeError("stop"))
    @patch("services.digital_twin_service.SessionLocal")
    def test_empty_db_key_still_uses_default_auth(self, session_cls, ssh_cls):
        session_cls.return_value = MagicMock()
        server = SimpleNamespace(
            id=1,
            name="75",
            ip="10.20.152.75",
            ssh_user="root",
            ssh_key="",
            ssh_port=22,
        )

        result = _collect_server(server)
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "unreachable")
        self.assertEqual(result["server_id"], 1)
        ssh_cls.assert_called_once_with(
            host="10.20.152.75",
            username="root",
            key_content=None,
            port=22,
        )


class GpuDetailsParseTest(unittest.TestCase):
    def test_na_row_does_not_drop_whole_host(self):
        ssh = MagicMock()
        ssh.exec_command.return_value = (
            0,
            "0, 10, 1000, 80000, 40, 80, NVIDIA A800\n"
            "1, [N/A], [N/A], [N/A], [N/A], [N/A], NVIDIA A800\n",
            "",
        )
        gpus = _get_gpu_details(ssh)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["index"], 0)


if __name__ == "__main__":
    unittest.main()
