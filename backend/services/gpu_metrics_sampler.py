"""GPU 指标历史采样调度器。

问题背景：数字孪生只有「当下」快照（每次打开页面现采），无法回答
「这台机昨天几点开始爆显存」「这张卡过去一周利用率多少」这类回溯
问题。手工翻 nvidia-smi 不现实，需要周期采样入库。

设计（延续便宜/昂贵分层）：
- 周期（默认 60s，LIUGUANG_GPU_SAMPLE_INTERVAL，0=关闭）对所有服务器
  并行执行一条 SSH nvidia-smi 查询（与数字孪生同款命令，毫秒级），
  每卡一行入库；
- 失败静默跳过（该轮该服务器无样本），熔断器打开时快速失败不占 SSH；
- 滚动清理：每 LIUGUANG_GPU_SAMPLE_RETENTION_HOURS（默认 336h=14天）
  的 1/4 间隔删一次过期样本（DELETE 走索引，量小毫秒级）；
- 采样线程 daemon：进程退出不阻塞。

查询接口：GET /api/servers/{id}/gpu-history?hours=24&gpu=0
返回按 (gpu_index, sampled_at) 排序的时间序列，前端画折线图。
"""
from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from database.models import GpuMetricSample, Server, SessionLocal
from services.ssh_circuit_breaker import (
    SSHCircuitOpen,
    circuit_breaker,
    guard_background_ssh,
    is_ssh_failure,
)
from services.ssh_service import SSHService

logger = logging.getLogger(__name__)

_QUERY = (
    "nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,"
    "temperature.gpu,power.draw --format=csv,noheader,nounits"
)


def _parse_samples(output: str) -> list[tuple[int, int, int, int, int | None, int | None]]:
    """解析 nvidia-smi 输出为样本行；坏行跳过（[N/A] 等驱动差异）。"""
    rows: list[tuple[int, int, int, int, int | None, int | None]] = []
    for line in (output or "").strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            idx = int(parts[0])
            util = int(float(parts[1])) if parts[1] else 0
            mem_used = int(float(parts[2])) if parts[2] else 0
            mem_total = int(float(parts[3])) if parts[3] else 0
            temp = int(float(parts[4])) if len(parts) > 4 and parts[4] else None
            power = int(float(parts[5])) if len(parts) > 5 and parts[5] else None
            rows.append((idx, util, mem_used, mem_total, temp, power))
        except (ValueError, IndexError):
            continue
    return rows


def _sample_server(server_id: int, ip: str, user: str, key: str | None, port: int) -> int:
    """单机采样，返回入库行数。失败返回 0（调用方静默跳过）。"""
    ssh = None
    samples: list[tuple[int, int, int, int, int | None, int | None]] = []
    try:
        guard_background_ssh(ip)
        ssh = SSHService(host=ip, username=user, key_content=key or None, port=port or 22)
        circuit_breaker.record_success(ip)
        code, out, _err = ssh.exec_command(_QUERY, timeout=15)
        if code != 0:
            return 0
        samples = _parse_samples(out)
    except Exception as exc:
        if not isinstance(exc, SSHCircuitOpen) and is_ssh_failure(exc):
            circuit_breaker.record_failure(ip)
        return 0
    finally:
        if ssh:
            ssh.close()

    if not samples:
        return 0

    db = SessionLocal()
    try:
        now = datetime.utcnow()
        db.bulk_save_objects([
            GpuMetricSample(
                server_id=server_id,
                gpu_index=idx,
                sampled_at=now,
                gpu_util=util,
                memory_used_mi=mem_used,
                memory_total_mi=mem_total,
                temperature=temp,
                power_w=power,
            )
            for idx, util, mem_used, mem_total, temp, power in samples
        ])
        db.commit()
        return len(samples)
    except Exception:
        db.rollback()
        return 0
    finally:
        db.close()


class GpuMetricsSampler:
    """周期采样 + 滚动清理。"""

    def __init__(
        self,
        interval: int | None = None,
        retention_hours: int | None = None,
    ):
        self.interval = interval if interval is not None else int(
            os.environ.get("LIUGUANG_GPU_SAMPLE_INTERVAL", "60")
        )
        self.retention_hours = retention_hours if retention_hours is not None else int(
            os.environ.get("LIUGUANG_GPU_SAMPLE_RETENTION_HOURS", "336")
        )
        self._running = False
        self._timer: threading.Timer | None = None
        self._cleanup_counter = 0

    @property
    def enabled(self) -> bool:
        return self.interval > 0

    def start(self):
        if not self.enabled:
            logger.info("GpuMetricsSampler 已禁用 (LIUGUANG_GPU_SAMPLE_INTERVAL=0)")
            return
        if self._running:
            return
        self._running = True
        self._schedule(0.0)
        logger.info(
            "GpuMetricsSampler 启动: interval=%ss retention=%sh", self.interval, self.retention_hours
        )

    def stop(self):
        self._running = False
        if self._timer:
            self._timer.cancel()
            self._timer = None

    def _schedule(self, delay: float):
        if not self._running:
            return
        self._timer = threading.Timer(delay, self._tick)
        self._timer.daemon = True
        self._timer.start()

    def _tick(self):
        if not self._running:
            return
        try:
            self._run_once()
        except Exception:
            logger.exception("GPU 采样轮次异常")
        finally:
            if self._running:
                self._schedule(self.interval)

    def _run_once(self):
        db = SessionLocal()
        try:
            servers = db.query(Server).all()
        finally:
            db.close()
        if not servers:
            return

        with ThreadPoolExecutor(max_workers=min(len(servers), 8)) as pool:
            futures = [
                pool.submit(
                    _sample_server,
                    s.id, s.ip, s.ssh_user, s.ssh_key, s.ssh_port or 22,
                )
                for s in servers
            ]
            total = 0
            for fut in futures:
                try:
                    total += fut.result()
                except Exception:
                    logger.exception("GPU 采样单机任务异常")
        if total:
            logger.debug("GPU 采样完成: %d 行", total)

        # 每 4 小时清一次过期样本（约每 240 轮一次，DELETE 走索引毫秒级）
        self._cleanup_counter += 1
        if self._cleanup_counter >= max(1, (4 * 3600) // max(self.interval, 1)):
            self._cleanup_counter = 0
            self._cleanup()

    def _cleanup(self):
        db = SessionLocal()
        try:
            cutoff = datetime.utcnow() - timedelta(hours=self.retention_hours)
            deleted = db.query(GpuMetricSample).filter(
                GpuMetricSample.sampled_at < cutoff
            ).delete(synchronize_session=False)
            db.commit()
            if deleted:
                logger.info("GPU 样本滚动清理: 删除 %d 行（< %s）", deleted, cutoff)
        except Exception:
            db.rollback()
            logger.exception("GPU 样本清理失败")
        finally:
            db.close()


def query_gpu_history(db: Session, server_id: int, hours: int = 24, gpu_index: int | None = None) -> dict:
    """查询时间序列（供 API 层）。自动降采样：点数 > 1500 时按小时聚合。"""
    since = datetime.utcnow() - timedelta(hours=hours)
    q = db.query(GpuMetricSample).filter(
        GpuMetricSample.server_id == server_id,
        GpuMetricSample.sampled_at >= since,
    )
    if gpu_index is not None:
        q = q.filter(GpuMetricSample.gpu_index == gpu_index)
    rows = q.order_by(GpuMetricSample.gpu_index, GpuMetricSample.sampled_at).all()

    points = [
        {
            "gpu": r.gpu_index,
            "t": r.sampled_at.isoformat(),
            "util": r.gpu_util,
            "mem_used": r.memory_used_mi,
            "mem_total": r.memory_total_mi,
            "temp": r.temperature,
            "power": r.power_w,
        }
        for r in rows
    ]

    # 降采样：60s 间隔 x 24h = 1440 点/卡，接近前端渲染上限；
    # 更长窗口（7d=10080 点）按小时均值聚合到 ~168 点
    if len(points) > 1500:
        buckets: dict[tuple[int, str], list[dict]] = {}
        for p in points:
            hour_key = p["t"][:13]  # "2026-10-25T14"
            buckets.setdefault((p["gpu"], hour_key), []).append(p)
        points = []
        for (gpu, hk), group in sorted(buckets.items()):
            n = len(group)
            points.append({
                "gpu": gpu,
                "t": f"{hk}:00:00",
                "util": round(sum(g["util"] for g in group) / n),
                "mem_used": round(sum(g["mem_used"] for g in group) / n),
                "mem_total": group[-1]["mem_total"],
                "temp": round(sum(g["temp"] or 0 for g in group) / n) or None,
                "power": round(sum(g["power"] or 0 for g in group) / n) or None,
            })
        points.sort(key=lambda p: (p["gpu"], p["t"]))

    gpus = sorted({p["gpu"] for p in points})
    return {"server_id": server_id, "hours": hours, "gpus": gpus, "points": points}
