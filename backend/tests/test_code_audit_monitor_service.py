import json
import unittest
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
