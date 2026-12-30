"""gpu_metrics_sampler 单测：解析、查询降采样、滚动清理。"""
import sys
import os
import unittest
import unittest.mock
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.gpu_metrics_sampler import _parse_samples  # noqa: E402


class ParseSamplesTest(unittest.TestCase):
    def test_normal_rows(self):
        out = "0, 45, 40960, 81920, 65, 310.5\n1, 0, 1024, 81920, 38, 85.2\n"
        rows = _parse_samples(out)
        self.assertEqual(len(rows), 2)
        idx, util, used, total, temp, power = rows[0]
        self.assertEqual((idx, util, used, total, temp, power), (0, 45, 40960, 81920, 65, 310))

    def test_na_values_skipped_not_crash(self):
        # MIG / 新驱动输出 [N/A]，坏行跳过不炸整轮
        out = "0, 45, 40960, 81920, 65, 310.5\n1, [N/A], [N/A], [N/A], [N/A], [N/A]\n2, 10, 2048, 81920, 40, 90\n"
        rows = _parse_samples(out)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], 0)
        self.assertEqual(rows[1][0], 2)

    def test_empty_and_garbage(self):
        self.assertEqual(_parse_samples(""), [])
        self.assertEqual(_parse_samples(None), [])
        self.assertEqual(_parse_samples("not,a,valid,row,at,all"), [])


class SamplerRoundTest(unittest.TestCase):
    def test_one_server_failure_does_not_skip_cleanup_counter(self):
        from services.gpu_metrics_sampler import GpuMetricsSampler

        sampler = GpuMetricsSampler(interval=60, retention_hours=1)
        sampler._cleanup_counter = 10**9  # 强制本轮走清理
        cleaned = {"n": 0}

        def boom(*_a, **_k):
            raise RuntimeError("ssh down")

        with unittest.mock.patch("services.gpu_metrics_sampler.SessionLocal") as sess, \
             unittest.mock.patch("services.gpu_metrics_sampler._sample_server", side_effect=boom), \
             unittest.mock.patch.object(sampler, "_cleanup", side_effect=lambda: cleaned.__setitem__("n", cleaned["n"] + 1)):
            db = unittest.mock.MagicMock()
            server = unittest.mock.MagicMock()
            server.id = 1
            server.ip = "1.1.1.1"
            server.ssh_user = "root"
            server.ssh_key = None
            server.ssh_port = 22
            db.query.return_value.all.return_value = [server]
            sess.return_value = db
            sampler._run_once()
        self.assertEqual(cleaned["n"], 1)

    def test_sample_server_records_circuit_failure(self):
        from services.gpu_metrics_sampler import _sample_server

        with unittest.mock.patch(
            "services.gpu_metrics_sampler.guard_background_ssh"
        ), unittest.mock.patch(
            "services.gpu_metrics_sampler.SSHService",
            side_effect=RuntimeError("ssh down"),
        ), unittest.mock.patch(
            "services.gpu_metrics_sampler.circuit_breaker"
        ) as breaker, unittest.mock.patch(
            "services.gpu_metrics_sampler.is_ssh_failure", return_value=True
        ):
            n = _sample_server(1, "1.1.1.1", "root", None, 22)
        self.assertEqual(n, 0)
        breaker.record_failure.assert_called_once_with("1.1.1.1")


if __name__ == "__main__":
    unittest.main()
