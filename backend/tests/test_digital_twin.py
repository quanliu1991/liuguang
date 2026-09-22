import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.digital_twin_service import _collect_server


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

        self.assertIsNone(_collect_server(server))
        ssh_cls.assert_called_once_with(
            host="10.20.152.75",
            username="root",
            key_content=None,
            port=22,
        )


if __name__ == "__main__":
    unittest.main()
