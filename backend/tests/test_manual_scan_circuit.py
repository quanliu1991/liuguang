"""手动扫描应绕过后台 SSH 熔断。"""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from services.ssh_circuit_breaker import SSHCircuitOpen


class ManualScanBypassTest(unittest.TestCase):
    def test_manual_scan_does_not_call_guard(self):
        from services.container_scan_service import scan_server_containers

        server = SimpleNamespace(
            id=1, name="s", ip="10.0.0.1", ssh_user="root", ssh_key=None, ssh_port=22,
        )
        db = MagicMock()
        with patch(
            "services.container_scan_service.guard_background_ssh",
            side_effect=SSHCircuitOpen("10.0.0.1", 3, 60),
        ) as guard, patch(
            "services.container_scan_service.SSHService",
            side_effect=RuntimeError("connect blocked for test"),
        ):
            result = scan_server_containers(db, server, missing_threshold=1, bypass_circuit=True)
        guard.assert_not_called()
        self.assertTrue(result["errors"])
