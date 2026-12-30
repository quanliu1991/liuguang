"""SSH 失败熔断器（R2）。

证据（PRD-v0.0.6）：10 月 journal 6,620 条 ERROR 中 ~90% 来自对不可达服务器
的无退避 SSH 轮询（超时 2263 + 端口不通 874 + 认证失败 46）。数字孪生、容器
扫描、GPU 采集三个子系统各自为政，同一台死机每分钟被重复探测。

设计：进程内按 host 记录连续失败次数，达到阈值后进入熔断——在退避窗口内
直接拒绝新连接（快速失败，不发 SSH 包），窗口指数递增（1min→5min→15min 封顶）。
任何一次成功即清零恢复。servers 表的 ssh_consecutive_failures / last_seen_at
做跨周期持久化（重启不丢状态），UI 展示「不可达 · 上次成功 X 分钟前」。

刻意不做的：
- 不做跨进程共享（单 uvicorn worker，进程内字典足够）
- 不熔断用户主动点击的操作（部署/删除仍走原路，由 SSH 自身超时兜底）——
  只拦截后台周期采集（数字孪生/扫描/GPU 轮询）
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# 连续失败达到该阈值进入熔断
FAILURE_THRESHOLD = 3
# 退避序列（秒）：1min → 5min → 15min 封顶
BACKOFF_SEQUENCE = (60, 300, 900)


class SSHCircuitOpen(Exception):
    """熔断打开：退避窗口内拒绝发起连接。

    消息面向日志/UI，不含敏感信息。
    """

    def __init__(self, host: str, failures: int, retry_in_seconds: int):
        self.host = host
        self.failures = failures
        self.retry_in_seconds = retry_in_seconds
        minutes = max(1, round(retry_in_seconds / 60))
        super().__init__(
            f"服务器 {host} 连续失败 {failures} 次已熔断，约 {minutes} 分钟后自动重试"
        )


@dataclass
class _HostState:
    consecutive_failures: int = 0
    last_failure_at: float = 0.0
    last_success_at: float = 0.0
    open_until: float = 0.0  # 熔断打开的截止时间戳；0 = 未熔断

    def backoff_seconds(self) -> int:
        if self.consecutive_failures <= 0:
            return 0
        # 第 3 次失败 → 60s；第 4 次 → 300s；第 5 次起 → 900s 封顶
        idx = min(self.consecutive_failures - FAILURE_THRESHOLD, len(BACKOFF_SEQUENCE) - 1)
        return BACKOFF_SEQUENCE[max(0, idx)]


class SSHCircuitBreaker:
    """进程内 SSH 失败熔断器（按 host 维度，线程安全）。"""

    def __init__(self) -> None:
        self._states: Dict[str, _HostState] = {}
        self._lock = threading.Lock()

    def _state(self, host: str) -> _HostState:
        state = self._states.get(host)
        if state is None:
            state = _HostState()
            self._states[host] = state
        return state

    def check(self, host: str, *, now: Optional[float] = None) -> None:
        """发起连接前调用：熔断打开时抛 SSHCircuitOpen。"""
        ts = now if now is not None else time.time()
        with self._lock:
            state = self._states.get(host)
            if state is None or state.open_until <= ts:
                return
            retry_in = int(state.open_until - ts)
        raise SSHCircuitOpen(host, self._snapshot_failures(host), retry_in)

    def record_success(self, host: str, *, now: Optional[float] = None) -> None:
        """连接成功：清零并解除熔断。"""
        ts = now if now is not None else time.time()
        with self._lock:
            state = self._state(host)
            was_open = state.open_until > ts
            state.consecutive_failures = 0
            state.last_success_at = ts
            state.open_until = 0.0
        if was_open:
            logger.info("SSH 熔断恢复: %s", host)

    def record_failure(self, host: str, *, now: Optional[float] = None) -> int:
        """连接失败：累加计数，达到阈值即打开熔断。返回当前连续失败数。"""
        ts = now if now is not None else time.time()
        with self._lock:
            state = self._state(host)
            state.consecutive_failures += 1
            state.last_failure_at = ts
            if state.consecutive_failures >= FAILURE_THRESHOLD:
                state.open_until = ts + state.backoff_seconds()
                failures = state.consecutive_failures
                backoff = state.backoff_seconds()
            else:
                failures = state.consecutive_failures
                backoff = 0
        if backoff:
            logger.warning(
                "SSH 熔断打开: %s（连续失败 %d 次，退避 %ds）", host, failures, backoff
            )
        return failures

    def status(self, host: str, *, now: Optional[float] = None) -> Dict[str, object]:
        """查询状态（UI/调试用）。"""
        ts = now if now is not None else time.time()
        with self._lock:
            state = self._states.get(host)
            if state is None:
                return {"host": host, "state": "closed", "consecutive_failures": 0}
            is_open = state.open_until > ts
            return {
                "host": host,
                "state": "open" if is_open else "closed",
                "consecutive_failures": state.consecutive_failures,
                "retry_in_seconds": max(0, int(state.open_until - ts)) if is_open else 0,
                "last_success_at": (
                    datetime.utcfromtimestamp(state.last_success_at).isoformat()
                    if state.last_success_at
                    else None
                ),
            }

    def _snapshot_failures(self, host: str) -> int:
        with self._lock:
            state = self._states.get(host)
            return state.consecutive_failures if state else 0


# 模块级单例：全后端共享
circuit_breaker = SSHCircuitBreaker()


def is_ssh_failure(exc: Exception) -> bool:
    """判断异常是否为 SSH 连接/执行类故障（用于熔断计数）。

    DB 锁冲突（OperationalError）、JSON 解析错误等与服务器可达性无关的
    异常不应计入熔断，否则 3 次无关故障就会把服务器误熔断 1-15 分钟。
    """
    import socket

    import paramiko

    if isinstance(
        exc, (paramiko.SSHException, socket.error, socket.timeout, OSError, EOFError)
    ):
        return True
    # TimeoutError 由 exec_command 墙钟超时抛出（远程命令挂死 = 连接不可靠）
    if isinstance(exc, TimeoutError):
        return True
    return False


def guard_background_ssh(host: str) -> None:
    """后台周期采集（孪生/扫描/GPU）连接前的守卫。

    用户主动操作不要调用此函数——那类操作必须让用户看到真实 SSH 错误。
    """
    circuit_breaker.check(host)
