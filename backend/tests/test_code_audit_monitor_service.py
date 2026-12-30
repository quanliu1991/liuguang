import json
import unittest
from unittest.mock import patch
import unittest.mock

from services.code_audit_monitor_service import (
    _extract_vllm_request_counts,
    _probe_service,
    _normalize_service_cfg,
)


class CodeAuditMonitorServiceTest(unittest.TestCase):
    def test_extracts_total_successful_requests_by_finished_reason(self):
        metrics = """
vllm:num_requests_running{engine="0",model_name="dsv4f"} 1.0
vllm:num_requests_waiting{engine="0",model_name="dsv4f"} 0.0
vllm:request_success_total{engine="0",finished_reason="stop",model_name="dsv4f"} 251423.0
vllm:request_success_total{engine="0",finished_reason="length",model_name="dsv4f"} 398.0
vllm:request_success_total{engine="0",finished_reason="abort",model_name="dsv4f"} 0.0
vllm:request_success_total{engine="0",finished_reason="error",model_name="dsv4f"} 0.0
vllm:request_success_total{engine="0",finished_reason="repetition",model_name="dsv4f"} 0.0
"""

        result = _extract_vllm_request_counts(metrics)

        self.assertIsNotNone(result)
        self.assertEqual(result["model_name"], "dsv4f")
        self.assertEqual(result["running"], 1)
        self.assertEqual(result["waiting"], 0)
        self.assertEqual(result["request_total"], 251821)

    def test_no_metrics_but_model_available_is_kept(self):
        cfg = _normalize_service_cfg("http://10.20.152.50:34005")
        with patch(
            "services.code_audit_monitor_service._fetch_metrics", return_value=None
        ), patch(
            "services.code_audit_monitor_service._fetch_model_name",
            return_value="dsv4f",
        ):
            result = _probe_service(cfg, "")

        self.assertEqual(result["status"], "no_metrics")
        self.assertEqual(result["model_name"], "dsv4f")
        self.assertIsNone(result["running"])
        self.assertIsNone(result["waiting"])

    def test_no_metrics_no_model_is_unreachable(self):
        cfg = _normalize_service_cfg("http://10.20.152.50:34006")
        with patch(
            "services.code_audit_monitor_service._fetch_metrics", return_value=None
        ), patch(
            "services.code_audit_monitor_service._fetch_model_name",
            return_value=None,
        ):
            result = _probe_service(cfg, "")

        self.assertEqual(result["status"], "unreachable")

    def test_snapshot_keeps_unreachable_rows(self):
        from services.code_audit_monitor_service import get_monitor_snapshot

        with patch(
            "services.code_audit_monitor_service._load_config",
            return_value={"extra_targets": ["http://10.0.0.1:8000"], "grafana_url_template": ""},
        ), patch(
            "services.code_audit_monitor_service._probe_service",
            return_value={"status": "unreachable", "url": "http://10.0.0.1:8000", "host": "10.0.0.1", "port": 8000},
        ):
            snap = get_monitor_snapshot()
        self.assertEqual(len(snap["services"]), 1)
        self.assertEqual(snap["services"][0]["status"], "unreachable")

    def test_fetch_skips_tls_verify(self):
        from services.code_audit_monitor_service import _fetch_model_name

        fake = unittest.mock.Mock()
        fake.status_code = 200
        fake.text = '{"data":[{"id":"m"}]}'
        with patch("services.code_audit_monitor_service.requests.get", return_value=fake) as get:
            _fetch_model_name("https://10.0.0.1:8443")
        self.assertFalse(get.call_args.kwargs.get("verify", True))

    def test_probe_falls_back_to_alternate_protocol(self):
        cfg = _normalize_service_cfg("http://10.0.0.1:8443")

        def metrics(url):
            if url.startswith("https://"):
                return {"running": 1, "waiting": 0, "request_total": 2, "model_name": "m"}
            return None

        with patch(
            "services.code_audit_monitor_service._fetch_metrics", side_effect=metrics
        ), patch(
            "services.code_audit_monitor_service._fetch_model_name", return_value=None
        ):
            result = _probe_service(cfg, "")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["url"].startswith("https://"))


if __name__ == "__main__":
    unittest.main()
