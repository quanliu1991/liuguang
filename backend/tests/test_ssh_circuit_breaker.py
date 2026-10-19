"""R2 SSH 熔断器测试。"""
import unittest

from services.ssh_circuit_breaker import (
    BACKOFF_SEQUENCE,
    FAILURE_THRESHOLD,
    SSHCircuitBreaker,
    SSHCircuitOpen,
)


class CircuitBreakerOpenTest(unittest.TestCase):
    def test_open_after_three_consecutive_failures(self):
        cb = SSHCircuitBreaker()
        host = "10.20.152.90"
        cb.record_failure(host, now=1000)
        cb.record_failure(host, now=1001)
        # 未达阈值不熔断
        cb.check(host, now=1002)
        cb.record_failure(host, now=1002)
        # 第 3 次失败 → 打开
        with self.assertRaises(SSHCircuitOpen) as ctx:
            cb.check(host, now=1003)
        self.assertEqual(ctx.exception.failures, 3)
        self.assertEqual(ctx.exception.retry_in_seconds, BACKOFF_SEQUENCE[0] - 1)

    def test_fourth_attempt_blocked_within_backoff(self):
        """PRD 验收标准 1：连续失败 3 次后第 4 次不再发起连接。"""
        cb = SSHCircuitBreaker()
        host = "h"
        for i in range(3):
            cb.record_failure(host, now=1000 + i)
        # 退避窗口（60s）内的每次 check 都被拒绝
        for t in (1003, 1010, 1059):
            with self.assertRaises(SSHCircuitOpen):
                cb.check(host, now=t)
        # 窗口过后放行
        cb.check(host, now=1000 + 3 + BACKOFF_SEQUENCE[0])

    def test_backoff_escalation_and_cap(self):
        cb = SSHCircuitBreaker()
        host = "h"
        for i in range(3):
            cb.record_failure(host, now=i)
        st = cb.status(host, now=30)  # 第 3 次失败在 t=2，退避 60s 到 t=62
        self.assertEqual(st["state"], "open")
        # 第 4 次失败 → 300s；第 5 次起 → 900s 封顶；第 9 次仍 900s
        cb.record_failure(host, now=200)
        self.assertAlmostEqual(cb.status(host, now=201)["retry_in_seconds"], BACKOFF_SEQUENCE[1], delta=1)
        cb.record_failure(host, now=300)
        self.assertAlmostEqual(cb.status(host, now=301)["retry_in_seconds"], BACKOFF_SEQUENCE[2], delta=1)
        for i in range(4):
            cb.record_failure(host, now=400 + i)
        # 第 9 次失败在 t=403，封顶退避 900s → open_until = 1303
        # 查询 t=1000（距失败 597s）应仍在窗口内；t=1304 已放行
        self.assertEqual(cb.status(host, now=1000)["state"], "open")
        cb.check(host, now=1304)

    def test_success_resets(self):
        cb = SSHCircuitBreaker()
        host = "h"
        for i in range(FAILURE_THRESHOLD):
            cb.record_failure(host, now=i)
        with self.assertRaises(SSHCircuitOpen):
            cb.check(host, now=10)
        # 成功一次 → 清零 + 解除
        cb.record_success(host, now=20)
        cb.check(host, now=21)
        st = cb.status(host, now=22)
        self.assertEqual(st["state"], "closed")
        self.assertEqual(st["consecutive_failures"], 0)

    def test_hosts_are_independent(self):
        cb = SSHCircuitBreaker()
        dead, alive = "dead", "alive"
        for i in range(FAILURE_THRESHOLD):
            cb.record_failure(dead, now=i)
        with self.assertRaises(SSHCircuitOpen):
            cb.check(dead, now=10)
        cb.check(alive, now=10)  # 别的主机不受影响

    def test_status_unknown_host(self):
        cb = SSHCircuitBreaker()
        st = cb.status("never-seen")
        self.assertEqual(st["state"], "closed")
        self.assertEqual(st["consecutive_failures"], 0)


if __name__ == "__main__":
    unittest.main()
