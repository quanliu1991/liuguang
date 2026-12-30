"""进程内事件总线：部署状态变化实时推送到前端（SSE）。

设计取舍：
- 不引 WebSocket / Redis：单进程部署（uvicorn --workers 1），进程内
  queue 列表足够；将来多 worker 再换 Redis pub/sub。
- 慢消费者保护：每个订阅者一个有界 deque，放满丢最旧（状态类消息
  只关心最新值，丢旧的无关紧要）；订阅者断开由 SSE 生成器 finally 注销。
- 事件来源（现有代码在写库后调用 emit）：
  * deploy_watch_service：watch 心跳同步的状态变化
  * container_scan_service：扫描同步/新增/清理
  * deployment_lifecycle_service：stop/start/restart 回写
  * app.py 部署进度终态（done/failed）

事件格式（与前端约定的最小信封）：
  {"type": "deployment.status", "deploy_id": 1, "data": {...}, "ts": 1698...}
前端收到后可精准刷新对应行，或全量轻拉一次列表兜底。
"""
import json
import logging
import threading
import time
from collections import deque
from typing import Any

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
# 每个订阅者：deque[(event_id, json_str)]，有界防慢消费者撑爆内存
_SUBSCRIBERS: dict[int, deque] = {}
_NEXT_SUB_ID = 0
_EVENT_SEQ = 0
_MAX_BUFFER = 200


def subscribe() -> tuple[int, deque]:
    """注册一个订阅者，返回 (sub_id, buffer)。buffer 由调用方轮询读取。"""
    global _NEXT_SUB_ID
    with _LOCK:
        sub_id = _NEXT_SUB_ID
        _NEXT_SUB_ID += 1
        buf: deque = deque(maxlen=_MAX_BUFFER)
        _SUBSCRIBERS[sub_id] = buf
        return sub_id, buf


def unsubscribe(sub_id: int) -> None:
    with _LOCK:
        _SUBSCRIBERS.pop(sub_id, None)


def emit(event_type: str, deploy_id: int | None = None, data: Any = None) -> None:
    """广播一条事件。绝不抛异常（调用方都是关键写路径）。"""
    global _EVENT_SEQ
    try:
        with _LOCK:
            _EVENT_SEQ += 1
            event_id = _EVENT_SEQ
            payload = json.dumps(
                {"id": event_id, "type": event_type, "deploy_id": deploy_id, "data": data, "ts": int(time.time() * 1000)},
                ensure_ascii=False,
                default=str,
            )
            for buf in _SUBSCRIBERS.values():
                buf.append(payload)
    except Exception:
        logger.exception("事件总线 emit 失败（type=%s）", event_type)


def subscriber_count() -> int:
    with _LOCK:
        return len(_SUBSCRIBERS)
