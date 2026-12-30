"""部署端口心跳监视。

问题背景：部署列表的「真实状态」只能靠 SSH 全量扫描同步（默认每小时），
服务器上外部 docker rm / 新起服务后，列表最长 ~2 小时才更新
（小时级扫描间隔 x missing_count=2 阈值）。把扫描频率调高又会被
全机 SSH 深扫（一台几十秒）拖垮网络与系统资源。

设计：把「感知变化」（便宜）与「确认状态」（昂贵）拆开——
1. 每 LIUGUANG_WATCH_INTERVAL 秒对所有已登记部署做一次 TCP connect
   心跳（毫秒级，不碰 SSH、不执行远程命令）；
2. 端口状态翻转（通->不通 / 不通->通）→ 只对那台服务器触发一次
   单机深扫（scan_server_containers），带 LIUGUANG_WATCH_SCAN_COOLDOWN
   防抖，端口抖动不会打爆 SSH；
3. 未登记的新服务（平台没记录的端口）仍靠每小时的 ScanScheduler
   兜底发现——心跳只覆盖已知部署；
4. watch 触发的深扫用 missing_threshold=1（端口消失 + docker inspect
   确认，双重信号，无需再等一个周期）；小时兜底扫描保持默认阈值 2；
   用户手动扫描走 API 层传入的阈值。

跳过心跳的对象：
- status == pending（部署中，端口状态本来就是过渡态）
- starting（生命周期启动中）会纳入心跳：端口就绪后触发深扫，把状态拉回 running
- health_reachability == internal（平台到该端口无路由，探测只会误报）
- port 缺失 / 0 的记录

启动行为：第一轮只建立基线不触发扫描——避免重启后一堆「库说 running
但服务早死了」的记录同时翻转让深扫风暴涌向所有服务器；启动时的
ScanScheduler 全量扫描已经负责把库拉平。

环境变量：
- LIUGUANG_WATCH_INTERVAL        心跳间隔秒数，默认 30；0 = 关闭监视
- LIUGUANG_WATCH_SCAN_COOLDOWN   同服务器自动深扫防抖窗口，默认 300 秒
- LIUGUANG_WATCH_PORT_TIMEOUT    TCP connect 超时秒数，默认 1.0
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time

from database.models import Deployment, Server, SessionLocal
from services.container_scan_service import scan_server_containers

logger = logging.getLogger(__name__)


def _tcp_reachable(host: str, port: int, timeout: float) -> bool:
    """TCP connect 探测端口是否在监听（毫秒级，无认证无命令执行）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except (OSError, OverflowError, ValueError):
        # OverflowError: 越界端口（扫描链路对 env PORT 无范围校验可能落库脏值）
        return False


class DeployWatchService:
    """部署端口心跳 + 变化触发的按需单机深扫。"""

    def __init__(
        self,
        interval: int | None = None,
        cooldown: int | None = None,
        port_timeout: float | None = None,
    ):
        self.interval = interval if interval is not None else int(
            os.environ.get("LIUGUANG_WATCH_INTERVAL", "30")
        )
        self.cooldown = cooldown if cooldown is not None else int(
            os.environ.get("LIUGUANG_WATCH_SCAN_COOLDOWN", "300")
        )
        self.port_timeout = port_timeout if port_timeout is not None else float(
            os.environ.get("LIUGUANG_WATCH_PORT_TIMEOUT", "1.0")
        )
        self._running = False
        self._timer: threading.Timer | None = None
        # deploy_id -> 端口是否可达（上轮结果）
        self._last_state: dict[int, bool] = {}
        self._baseline_done = False
        # server_id -> 上次自动深扫时间戳（防抖）
        self._last_scan_at: dict[int, float] = {}
        # 防抖窗口内被跳过的深扫：窗口过后即使没有新翻转也要补扫
        self._deferred_scans: dict[int, list[str]] = {}

    @property
    def enabled(self) -> bool:
        return self.interval > 0

    def start(self):
        if not self.enabled:
            logger.info("DeployWatchService 已禁用 (LIUGUANG_WATCH_INTERVAL=0)")
            return
        if self._running:
            logger.warning("DeployWatchService 已经在运行中")
            return
        self._running = True
        logger.info(
            "DeployWatchService 启动: 心跳间隔 %ss, 深扫防抖 %ss, 端口超时 %.1fs",
            self.interval, self.cooldown, self.port_timeout,
        )
        self._timer = threading.Timer(self.interval, self._tick)
        self._timer.daemon = True
        self._timer.start()

    def stop(self):
        self._running = False
        if self._timer:
            self._timer.cancel()
            self._timer = None
        logger.info("DeployWatchService 已停止")

    # ------------------------------------------------------------------
    def _tick(self):
        if not self._running:
            return
        try:
            self._run_once()
        except Exception as exc:
            # 单轮异常不能杀死定时链
            logger.error("DeployWatchService 心跳轮异常: %s", exc)
        finally:
            if self._running:
                # 深扫可能耗时数十秒：下一轮从本轮结束后再计时，天然不重叠
                self._timer = threading.Timer(self.interval, self._tick)
                self._timer.daemon = True
                self._timer.start()

    def _run_once(self):
        db = SessionLocal()
        try:
            rows = (
                db.query(Deployment, Server.ip)
                .join(Server, Deployment.server_id == Server.id)
                .filter(Deployment.status != "pending")
                .all()
            )

            targets = []  # (deploy_id, server_id, host, port, status)
            for deploy, ip in rows:
                # 已停止的服务（用户 stop）：端口必然不通，探测/深扫都是噪声
                if deploy.status == "stopped":
                    continue
                # 仅内部可达的服务：平台网络到不了那个端口，探测只有误报
                if (deploy.health_reachability or "") == "internal":
                    continue
                if not ip or not deploy.port:
                    continue
                # 越界端口直接跳过：create_connection 对超范围端口抛
                # OverflowError，一条脏数据会让整轮心跳中途炸掉、基线永远建不成
                if not (1 <= int(deploy.port) <= 65535):
                    continue
                targets.append((deploy.id, deploy.server_id, ip, deploy.port, deploy.status))

            now_state: dict[int, bool] = {}
            changed_servers: dict[int, list[str]] = {}
            for deploy_id, server_id, host, port, status in targets:
                reachable = _tcp_reachable(host, port, self.port_timeout)
                now_state[deploy_id] = reachable
                if not self._baseline_done:
                    continue
                prev = self._last_state.get(deploy_id)
                starting_ready = status == "starting" and reachable
                flipped = prev is not None and prev != reachable
                if not starting_ready and not flipped:
                    continue
                if starting_ready:
                    reason = f"#{deploy_id} 启动中端口 {host}:{port} 已就绪"
                else:
                    arrow = "通 -> 不通" if prev else "不通 -> 通"
                    reason = f"#{deploy_id} 端口 {host}:{port} {arrow}"
                changed_servers.setdefault(server_id, []).append(reason)

            self._last_state = now_state
            if not self._baseline_done:
                self._baseline_done = True
                logger.info(
                    "DeployWatchService 基线建立: 监视 %d 个部署端口", len(targets)
                )
                return

            now = time.time()
            for server_id, reasons in list(self._deferred_scans.items()):
                if now - self._last_scan_at.get(server_id, 0.0) >= self.cooldown:
                    changed_servers.setdefault(server_id, reasons)

            if not changed_servers:
                return

            # 每台服务器一次深扫（同机多部署翻转合并），带防抖
            for server_id, reasons in changed_servers.items():
                starting_ready = any("启动中" in r for r in reasons)
                if (not starting_ready) and now - self._last_scan_at.get(server_id, 0.0) < self.cooldown:
                    logger.info(
                        "[watch] 服务器 #%s 端口翻转但处于防抖窗口内，跳过深扫: %s",
                        server_id, "; ".join(reasons),
                    )
                    self._deferred_scans[server_id] = reasons
                    continue
                server = db.query(Server).filter(Server.id == server_id).first()
                if not server:
                    continue
                self._deferred_scans.pop(server_id, None)
                self._last_scan_at[server_id] = now
                logger.info("[watch] 触发单机深扫 %s: %s", server.name, "; ".join(reasons))
                try:
                    # 端口消失/恢复 + docker inspect 确认 = 双重信号，
                    # missing_threshold=1 即时清理/同步，无需再等一个周期
                    result = scan_server_containers(db, server, missing_threshold=1)
                    logger.info(
                        "[watch] 深扫完成 %s: synced=%s added=%s removed=%s",
                        server.name, result.get("synced"), result.get("added"),
                        result.get("removed"),
                    )
                except Exception as exc:
                    # 熔断打开（SSHCircuitOpen）等快速失败也走这里，防抖已挡住重试风暴
                    logger.warning("[watch] 深扫 %s 失败: %s", server.name, exc)
        finally:
            db.close()
