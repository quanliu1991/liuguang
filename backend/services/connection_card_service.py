"""连接信息卡：为部署生成统一的第三方接入信息（R1）。

证据（PRD-v0.0.6）：消息 102/104/106/110/111 反复索要连接信息、追问 api_key；
deployments 表 14/20 条 api_key 为空。目标：30 秒内拿到 base_url / model_name /
api_key 状态，不再靠对话追问。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from database.models import Deployment, Model, Server
from services.curl_generate_service import effective_service_type_for_deploy

logger = logging.getLogger(__name__)

# api_key 已设置时的打码展示（前 4 + 后 2），既可辨认又不泄露完整凭据
_MASK_KEEP_PREFIX = 4
_MASK_KEEP_SUFFIX = 2


def _mask_api_key(api_key: str) -> str:
    if not api_key:
        return ""
    if len(api_key) <= _MASK_KEEP_PREFIX + _MASK_KEEP_SUFFIX:
        return "***"
    return f"{api_key[:_MASK_KEEP_PREFIX]}***{api_key[-_MASK_KEEP_SUFFIX:]}"


def _openai_style_base_url(protocol: str, host: str, port: int) -> str:
    proto = (protocol or "http").lower()
    return f"{proto}://{host}:{port}/v1"


def build_connection_card(
    deploy: Deployment,
    server: Server,
    model: Optional[Model] = None,
    *,
    effective_port: Optional[int] = None,
    runtime_model_name: Optional[str] = None,
    runtime_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """生成单个部署的连接卡。

    - model_name 优先级：运行时探测 > 库内 detected_model_name > 登记名
    - api_key 优先级：运行时 > 库内；仅返回 masked 形态与 has_api_key 布尔
    - 端口优先运行时 effective_host_port（容器实际映射），否则库内登记端口
    """
    service_type = effective_service_type_for_deploy(
        getattr(deploy, "service_type", None),
        getattr(deploy, "image", None),
        getattr(deploy, "service_name", None),
        getattr(deploy, "template_name", None),
    )
    protocol = (getattr(deploy, "protocol", None) or "http").lower()
    port = int(effective_port or deploy.port or 0)

    model_name = (
        runtime_model_name
        or getattr(deploy, "detected_model_name", None)
        or getattr(deploy, "model_name", None)
        or (model.name if model else "")
        or ""
    )

    api_key = runtime_api_key or (getattr(deploy, "api_key", None) or "")
    has_api_key = bool(api_key)

    return {
        "service_name": deploy.service_name,
        "service_type": service_type,
        "base_url": _openai_style_base_url(protocol, server.ip, port),
        "model_name": model_name,
        "has_api_key": has_api_key,
        "api_key_masked": _mask_api_key(api_key) if has_api_key else "",
        "api_key_hint": "已设置（请求需带 Authorization: Bearer）" if has_api_key else "未设置（内网直连，无需鉴权）",
        "protocol": protocol,
        "host": server.ip,
        "port": port,
    }


def build_connection_card_from_runtime(
    deploy: Deployment,
    server: Server,
    model: Optional[Model] = None,
    runtime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """用 CURL 同一套运行时元数据生成连接卡；探测失败时退回库内字段。"""
    runtime = runtime or {}
    protocol = (runtime.get("protocol") or getattr(deploy, "protocol", None) or "http")
    card = build_connection_card(
        deploy,
        server,
        model,
        effective_port=runtime.get("effective_host_port"),
        runtime_model_name=runtime.get("model"),
        runtime_api_key=runtime.get("api_key"),
    )
    if protocol and protocol != card.get("protocol"):
        card["protocol"] = str(protocol).lower()
        card["base_url"] = _openai_style_base_url(card["protocol"], server.ip, int(card["port"]))
    return card


def list_connection_cards(db) -> list[Dict[str, Any]]:
    """为全部部署生成连接卡（列表页与智能体共用）。"""
    rows = (
        db.query(Deployment, Server, Model)
        .join(Server, Deployment.server_id == Server.id)
        .outerjoin(Model, Deployment.model_id == Model.id)
        .all()
    )
    cards = []
    for deploy, server, model in rows:
        try:
            cards.append(build_connection_card(deploy, server, model))
        except Exception as exc:
            logger.warning("生成连接卡失败 deployment=%s: %s", deploy.id, exc)
    return cards
