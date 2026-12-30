"""部署健康状态自动探测调度器。

问题背景：部署列表的「健康状态」列只有在用户手动点健康检查按钮时才会
更新（手动路径 = SSH docker inspect 取运行时元数据 + 外部探测 + 失败后
SSH 节点内探测，单次数秒到数十秒），日常无人点就一直显示「未检测」。

设计（延续 watch 服务的分层原则——便宜感知、昂贵确认）：
- 周期（默认 5 分钟，LIUGUANG_HEALTH_PROBE_INTERVAL，0=关闭）对全部
  非 pending 部署做一轮「纯外部 HTTP 探测」：GET /v1/models（零推理
  开销，不在模型服务侧留推理请求）；服务不实现该接口（404/405）时
  回退真实 POST 推理探测（run_lightweight_health_check）。全程不碰 SSH；
- 单探测 asyncio.wait_for 超时（默认 15s），Semaphore(8) 限并发；
- 跳过对象：pending（过渡态）、无端口/无 IP 记录。
  health_reachability=internal 仍会再探：当时平台可能没路由，后来通了
  就要改回 external。外部探测没有 HTTP 结果时，保留原来的「仅内部可达」，
  不把它改成超时或未检测；
- 只写「确定性」结果到 DB：
  * healthy            → status=healthy, reachability=external
  * auth_failed        → status=auth_failed, reachability=external
  * unhealthy 且有 HTTP 响应码（服务在应答，4xx/5xx）→ 落库
  * 上述结果若带上探通的协议（http/https），回写 deployment.protocol
  * timeout，以及连接层失败（status_code=0，连接被拒/SSL/两种协议都
    讲不通）→ 不写成失败。容器仍是 running 时，这类结果不能说明服务挂了；
    若库里留着超时或「异常且可达性未知」，改回 unknown，避免列表上
    运行中却显示超时/异常。
- 探测同时会更新 service_probe_service 的内存结果缓存
  （/api/deployments/{id}/probe 读到的是最近一轮自动探测）。

与手动检查的分工：自动 = 低成本高频的外部视角巡检（/v1/models，
不消耗 token）；手动 = 真实推理请求（chat/embeddings/rerank POST）+
带运行时元数据（SSH 取 served-model-name/api_key/端口）+ 节点内探测
的深度诊断。手动按钮语义不变。

启动即跑第一轮（重启后几分钟内列表就不再是「未检测」），之后按间隔
调度；单轮耗时被 wait_for 封顶，与间隔（分钟级）不可能重叠。
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading

from database.models import Deployment, Model, Server, SessionLocal
from services.curl_generate_service import effective_service_type_for_deploy

logger = logging.getLogger(__name__)

# GET /v1/models 单次 15s；协议回退再 15s；404 后 POST 探测 30s，协议再回退 30s。
AUTO_PROBE_TIMEOUT_SECONDS = 90.0


class HealthProbeScheduler:
    """部署健康状态自动探测（纯外部 HTTP，无 SSH）。"""

    def __init__(
        self,
        interval: int | None = None,
        probe_timeout: float = AUTO_PROBE_TIMEOUT_SECONDS,
        concurrency: int = 8,
    ):
        self.interval = interval if interval is not None else int(
            os.environ.get("LIUGUANG_HEALTH_PROBE_INTERVAL", "300")
        )
        self.probe_timeout = probe_timeout
        self.concurrency = concurrency
        self._running = False
        self._timer: threading.Timer | None = None

    @property
    def enabled(self) -> bool:
        return self.interval > 0

    def start(self):
        if not self.enabled:
            logger.info("HealthProbeScheduler 已禁用 (LIUGUANG_HEALTH_PROBE_INTERVAL=0)")
            return
        if self._running:
            logger.warning("HealthProbeScheduler 已经在运行中")
            return
        self._running = True
        logger.info(
            "HealthProbeScheduler 启动: 探测间隔 %ds, 单探测超时 %.0fs, 并发 %d",
            self.interval, self.probe_timeout, self.concurrency,
        )
        # 启动即跑第一轮（线程里跑 asyncio 事件循环，不堵启动）
        threading.Thread(target=self._tick, name="health-probe", daemon=True).start()

    def stop(self):
        self._running = False
        if self._timer:
            self._timer.cancel()
            self._timer = None
        logger.info("HealthProbeScheduler 已停止")

    # ------------------------------------------------------------------
    def _tick(self):
        if not self._running:
            return
        try:
            asyncio.run(self._run_round())
        except Exception as exc:
            # 单轮异常不能杀死定时链
            logger.error("HealthProbeScheduler 探测轮异常: %s", exc)
        finally:
            if self._running:
                # 下一轮从本轮结束后再计时，天然不重叠
                self._timer = threading.Timer(self.interval, self._tick)
                self._timer.daemon = True
                self._timer.start()

    def _load_targets(self) -> list[dict]:
        """收集本轮要探测的部署（纯 DB 查询，无 SSH）。"""
        db = SessionLocal()
        try:
            rows = (
                db.query(Deployment, Server.ip, Model.name)
                .join(Server, Deployment.server_id == Server.id)
                .outerjoin(Model, Deployment.model_id == Model.id)
                .filter(Deployment.status.notin_(("pending", "starting", "stopped", "failed")))
                .all()
            )
            targets = []
            for deploy, ip, model_name in rows:
                # internal 也要再探。外部一旦返回 HTTP 状态就改成 external；
                # 仍然连不上时，落库逻辑会留下原来的「仅内部可达」。
                if not ip or not deploy.port:
                    continue
                targets.append({
                    "id": deploy.id,
                    "service_name": deploy.service_name,
                    "ip": ip,
                    "port": int(deploy.port),
                    # 与手动检查相同的取名优先级（少了 SSH 实时覆盖那一步）
                    "model_label": (
                        deploy.detected_model_name
                        or deploy.model_name
                        or (model_name or "")
                    ),
                    "service_type": effective_service_type_for_deploy(
                        deploy.service_type, deploy.image,
                        deploy.service_name, deploy.template_name,
                    ),
                    "api_key": deploy.api_key or "",
                    "protocol": deploy.protocol or "http",
                    "image": deploy.image or "",
                })
            return targets
        finally:
            db.close()

    def _keys_for_same_image(self, image: str, deploy_id: int) -> list[str]:
        """同一镜像上已经存过的密钥。没配密钥的副本被 401 时用来再探一次。"""
        image = (image or "").strip()
        if not image:
            return []
        db = SessionLocal()
        try:
            rows = (
                db.query(Deployment.api_key)
                .filter(
                    Deployment.image == image,
                    Deployment.id != deploy_id,
                    Deployment.api_key.isnot(None),
                    Deployment.api_key != "",
                )
                .all()
            )
            keys: list[str] = []
            for (key,) in rows:
                if key and key not in keys:
                    keys.append(key)
            return keys[:3]
        finally:
            db.close()

    async def _probe_one(self, target: dict) -> dict:
        """单个部署的外部探测（GET /v1/models 轻量探测，不跑推理）。"""
        from services.service_probe_service import run_lightweight_health_check

        kwargs = dict(
            deploy_id=target["id"],
            host=target["ip"],
            port=target["port"],
            model_name=target["model_label"],
            service_type=target["service_type"],
            api_key=target["api_key"],
            protocol=target["protocol"],
            verify_ssl=False,
        )
        result = await run_lightweight_health_check(**kwargs)
        # 记录里没有密钥时，401 只说明这次没带密钥，不说明服务拒绝了已配置的密钥。
        # 同一镜像的其它副本通常共用一把密钥，借来再探；探通才把密钥写回这条记录。
        if result.get("status") == "auth_failed" and not (target.get("api_key") or "").strip():
            for borrowed in self._keys_for_same_image(target.get("image") or "", target["id"]):
                kwargs["api_key"] = borrowed
                retry = await run_lightweight_health_check(**kwargs)
                if retry.get("status") == "healthy":
                    retry = dict(retry)
                    retry["resolved_api_key"] = borrowed
                    return retry
        return result

    async def _run_round(self, probe_runner=None) -> dict[int, tuple[str, str]]:
        """跑一轮探测并落库。返回 {deploy_id: (status, reachability)} 实际写入项。

        probe_runner 可注入替代探测函数（测试用），签名为
        async (target: dict) -> dict（run_health_check 的返回结构）。
        """
        targets = self._load_targets()
        if not targets:
            return {}

        runner = probe_runner or self._probe_one
        sem = asyncio.Semaphore(self.concurrency)

        async def _guarded(target: dict) -> tuple[int, dict | None]:
            async with sem:
                try:
                    res = await asyncio.wait_for(
                        runner(target), timeout=self.probe_timeout
                    )
                    return target["id"], res
                except asyncio.TimeoutError:
                    # 探测整体超时（含连接挂起）→ 等价 timeout 结果
                    return target["id"], {
                        "status": "timeout", "status_code": 0,
                        "reachability": "unknown",
                    }
                except Exception as exc:
                    logger.warning(
                        "[health-probe] %s(#%s) 探测异常: %s",
                        target["service_name"], target["id"], exc,
                    )
                    return target["id"], None

        results = await asyncio.gather(*(_guarded(t) for t in targets))

        updates: dict[int, tuple[str, str]] = {}
        protocols: dict[int, str] = {}
        resolved_keys: dict[int, str] = {}
        # 没有 HTTP 状态码：不能据此判服务异常，并清掉旧的超时/异常
        inconclusive: set[int] = set()
        for deploy_id, res in results:
            if not res:
                continue
            status = res.get("status") or ""
            code = int(res.get("status_code") or 0)
            proto = (res.get("protocol") or "").lower()
            if status in ("healthy", "auth_failed"):
                updates[deploy_id] = (status, "external")
                if proto in ("http", "https"):
                    protocols[deploy_id] = proto
                resolved = res.get("resolved_api_key") or ""
                if resolved:
                    resolved_keys[deploy_id] = resolved
            elif status == "unhealthy" and code > 0:
                # 有 HTTP 响应码（4xx/5xx）＝服务在应答但业务失败
                updates[deploy_id] = (status, "external")
                if proto in ("http", "https"):
                    protocols[deploy_id] = proto
            elif status in ("timeout", "unhealthy"):
                inconclusive.add(deploy_id)
                logger.debug(
                    "[health-probe] #%s 没有 HTTP 结果（%s），不记成超时/异常",
                    deploy_id, status,
                )

        if updates or inconclusive:
            db = SessionLocal()
            try:
                target_ids = set(updates) | inconclusive
                rows = (
                    db.query(Deployment)
                    .filter(Deployment.id.in_(target_ids))
                    .all()
                )
                changed = 0
                for dep in rows:
                    # 探测发出后容器可能已被 stop；停掉的服务不能再标成健康
                    if dep.status in ("pending", "starting", "stopped", "failed"):
                        updates.pop(dep.id, None)
                        continue
                    if dep.id in inconclusive and dep.id not in updates:
                        stale = dep.health_status in ("timeout", "unhealthy") and (
                            dep.health_reachability or "unknown"
                        ) in ("unknown", "")
                        if stale:
                            dep.health_status = "unknown"
                            dep.health_reachability = "unknown"
                            changed += 1
                        continue
                    new_pair = updates[dep.id]
                    proto = protocols.get(dep.id)
                    row_changed = False
                    if proto in ("http", "https") and (dep.protocol or "http") != proto:
                        dep.protocol = proto
                        row_changed = True
                    resolved = resolved_keys.get(dep.id) or ""
                    if resolved and not (dep.api_key or "").strip():
                        dep.api_key = resolved
                        row_changed = True
                    if (dep.health_status, dep.health_reachability) != new_pair:
                        dep.health_status, dep.health_reachability = new_pair
                        row_changed = True
                    if row_changed:
                        changed += 1
                if changed:
                    db.commit()
                    logger.info(
                        "[health-probe] 本轮探测 %d 个部署, %d 个状态更新",
                        len(targets), changed,
                    )
            finally:
                db.close()
        else:
            logger.debug("[health-probe] 本轮探测 %d 个部署, 无状态变化", len(targets))

        return updates
