from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database.models import AgentAction, AgentAuditLog, AgentConversation, AgentEvent, AgentMessage
from services.agent.constants import (
    AGENT_ACTION_TYPES,
    CONFIRM_TOKEN_TTL_SECONDS,
    CONVERSATION_TITLE_MAX_CHARS,
    DEFAULT_CONVERSATION_TITLE,
    PLACEHOLDER_CONVERSATION_TITLES,
    UNDEPLOY_RISK_WARNING,
)
from services.agent.redaction import redact_value
from services.agent.state_machine import InvalidActionTransition, transition_action


class ActionConfirmError(ValueError):
    pass


class ConversationCreate(BaseModel):
    title: str = DEFAULT_CONVERSATION_TITLE


class MessageCreate(BaseModel):
    content: str
    page_context: dict[str, Any] = Field(default_factory=dict)
    form_draft: dict[str, Any] | None = None


class ActionConfirmRequest(BaseModel):
    confirm_token: str
    idempotency_key: str = ""


class ActionCancelRequest(BaseModel):
    reason: str = ""


def _utc_now() -> datetime:
    return datetime.utcnow()


def _canonical_params(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def write_audit(
    db: Session,
    *,
    event: str,
    conversation_id: int | None = None,
    action_id: int | None = None,
    actor: str = "agent",
    tool_name: str | None = None,
    summary: Any = None,
    status: str | None = None,
    duration_ms: int | None = None,
    client_id: str | None = None,
) -> AgentAuditLog:
    if isinstance(summary, (dict, list)):
        summary_text = json.dumps(redact_value(summary), ensure_ascii=False, default=str)
    else:
        summary_text = redact_value(summary) if summary is not None else None
    row = AgentAuditLog(
        conversation_id=conversation_id,
        action_id=action_id,
        actor=actor,
        event=event,
        tool_name=tool_name,
        summary=summary_text,
        status=status,
        duration_ms=duration_ms,
        client_id=client_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def conversation_title_from_content(content: str) -> str:
    """用用户消息做对话标题。空白压成一行，超长截断。"""
    text = " ".join((content or "").split())
    if not text:
        return ""
    if len(text) <= CONVERSATION_TITLE_MAX_CHARS:
        return text
    return text[:CONVERSATION_TITLE_MAX_CHARS].rstrip() + "…"


def apply_conversation_title(conversation: AgentConversation, content: str) -> bool:
    """占位标题（新对话等）在有内容后改成消息摘要。已有自定义标题不覆盖。"""
    if (conversation.title or "") not in PLACEHOLDER_CONVERSATION_TITLES:
        return False
    redacted = redact_value(content)
    title = conversation_title_from_content(redacted if isinstance(redacted, str) else "")
    if not title or title == conversation.title:
        return False
    conversation.title = title
    return True


def backfill_placeholder_titles(db: Session) -> None:
    """已有对话仍叫「新对话」时，用第一条用户消息补标题。"""
    placeholders = (
        db.query(AgentConversation)
        .filter(AgentConversation.title.in_(PLACEHOLDER_CONVERSATION_TITLES))
        .all()
    )
    if not placeholders:
        return
    ids = [row.id for row in placeholders]
    messages = (
        db.query(AgentMessage)
        .filter(AgentMessage.conversation_id.in_(ids), AgentMessage.role == "user")
        .order_by(AgentMessage.id.asc())
        .all()
    )
    first_by_conv: dict[int, str] = {}
    for message in messages:
        first_by_conv.setdefault(message.conversation_id, message.content or "")
    changed = False
    for conversation in placeholders:
        if apply_conversation_title(conversation, first_by_conv.get(conversation.id, "")):
            changed = True
    if changed:
        db.commit()


def create_conversation(db: Session, title: str = DEFAULT_CONVERSATION_TITLE) -> AgentConversation:
    conversation = AgentConversation(title=title or DEFAULT_CONVERSATION_TITLE, status="idle")
    db.add(conversation)
    db.commit()
    db.refresh(conversation)
    return conversation


def list_conversations(db: Session) -> list[AgentConversation]:
    backfill_placeholder_titles(db)
    return (
        db.query(AgentConversation)
        .order_by(AgentConversation.updated_at.desc(), AgentConversation.id.desc())
        .all()
    )


def get_conversation(db: Session, conversation_id: int) -> AgentConversation | None:
    return db.query(AgentConversation).filter(AgentConversation.id == conversation_id).first()


def delete_conversation(db: Session, conversation_id: int) -> bool:
    """删除一条对话及其消息、事件、提案和审计。进行中的对话不删。"""
    conversation = get_conversation(db, conversation_id)
    if not conversation:
        return False
    if conversation.status == "running":
        raise ValueError("对话正在进行，结束后再删除")
    for model in (AgentEvent, AgentMessage, AgentAction, AgentAuditLog):
        db.query(model).filter(model.conversation_id == conversation_id).delete(synchronize_session=False)
    db.delete(conversation)
    db.commit()
    return True


def touch_conversation(db: Session, conversation_id: int, status: str | None = None) -> None:
    conversation = get_conversation(db, conversation_id)
    if not conversation:
        return
    conversation.updated_at = _utc_now()
    if status is not None:
        conversation.status = status
    db.commit()


def create_message(
    db: Session,
    conversation_id: int,
    *,
    role: str,
    content: str = "",
    event_type: str | None = None,
    payload: Any = None,
) -> AgentMessage:
    payload_text = None
    if payload is not None:
        payload_text = json.dumps(redact_value(payload), ensure_ascii=False)
    stored_content = redact_value(content) if isinstance(content, str) else content
    message = AgentMessage(
        conversation_id=conversation_id,
        role=role,
        content=stored_content,
        event_type=event_type,
        payload=payload_text,
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    if role == "user" and isinstance(stored_content, str):
        conversation = get_conversation(db, conversation_id)
        if conversation is not None:
            apply_conversation_title(conversation, stored_content)
    touch_conversation(db, conversation_id)
    return message


def list_messages(db: Session, conversation_id: int, after_id: int = 0) -> list[AgentMessage]:
    query = db.query(AgentMessage).filter(AgentMessage.conversation_id == conversation_id)
    if after_id:
        query = query.filter(AgentMessage.id > after_id)
    return query.order_by(AgentMessage.id.asc()).all()


def append_event(
    db: Session,
    conversation_id: int,
    event_type: str,
    payload: dict[str, Any] | None = None,
) -> AgentEvent:
    event = AgentEvent(
        conversation_id=conversation_id,
        event_type=event_type,
        # default=str：兼容 payload 里携带的 datetime / Decimal / UUID 等
        # 非 JSON 原生类型（如 list_deployments 返回的 created_at），
        # 否则 json.dumps 直接抛 "Object of type datetime is not JSON serializable"
        payload=json.dumps(redact_value(payload or {}), ensure_ascii=False, default=str),
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


def list_events(db: Session, conversation_id: int, after_id: int = 0) -> list[AgentEvent]:
    query = db.query(AgentEvent).filter(AgentEvent.conversation_id == conversation_id)
    if after_id:
        query = query.filter(AgentEvent.id > after_id)
    return query.order_by(AgentEvent.id.asc()).all()


def get_action(db: Session, action_id: int) -> AgentAction | None:
    return db.query(AgentAction).filter(AgentAction.id == action_id).first()


def list_actions(db: Session, conversation_id: int) -> list[AgentAction]:
    return (
        db.query(AgentAction)
        .filter(AgentAction.conversation_id == conversation_id)
        .order_by(AgentAction.id.asc())
        .all()
    )


def propose_action(
    db: Session,
    *,
    conversation_id: int,
    action_type: str,
    params: dict[str, Any],
    warnings: list[str] | None = None,
) -> tuple[AgentAction, str]:
    if action_type not in AGENT_ACTION_TYPES:
        raise ValueError(f"unsupported action type: {action_type}")

    params_json = _canonical_params(params)
    raw_token = secrets.token_urlsafe(32)
    action_warnings = list(warnings or [])
    if action_type == "undeploy" and UNDEPLOY_RISK_WARNING not in action_warnings:
        action_warnings.insert(0, UNDEPLOY_RISK_WARNING)
    action = AgentAction(
        conversation_id=conversation_id,
        action_type=action_type,
        status="proposed",
        params_json=params_json,
        params_hash=_hash_text(params_json),
        confirm_token=_hash_text(raw_token),
        token_expires_at=_utc_now() + timedelta(seconds=CONFIRM_TOKEN_TTL_SECONDS),
        result_json=json.dumps({"warnings": action_warnings}, ensure_ascii=False),
    )
    db.add(action)
    db.commit()
    db.refresh(action)
    write_audit(
        db,
        event="action.proposed",
        conversation_id=conversation_id,
        action_id=action.id,
        actor="agent",
        summary={"action_type": action_type, "params": params},
        status="proposed",
    )
    return action, raw_token


def _as_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.replace(tzinfo=None)


def confirm_action(
    db: Session,
    action_id: int,
    confirm_token: str,
    idempotency_key: str = "",
) -> AgentAction:
    action = get_action(db, action_id)
    if not action:
        raise ActionConfirmError("action not found")

    if (
        idempotency_key
        and action.idempotency_key == idempotency_key
        and action.status in {"confirmed", "running", "succeeded"}
    ):
        return action

    expires_at = _as_naive_utc(action.token_expires_at)
    if expires_at and expires_at < _utc_now():
        _force_status(db, action, "expired")
        raise ActionConfirmError("confirm token expired")

    if action.status != "proposed":
        raise ActionConfirmError("action is not awaiting confirmation")

    if not action.confirm_token or _hash_text(confirm_token) != action.confirm_token:
        raise ActionConfirmError("invalid confirm token")

    try:
        transition_action(action.status, "confirmed")
    except InvalidActionTransition as exc:
        raise ActionConfirmError(str(exc)) from exc

    action.status = "confirmed"
    action.confirm_token = None
    action.idempotency_key = idempotency_key or action.idempotency_key
    action.updated_at = _utc_now()
    db.commit()
    db.refresh(action)
    write_audit(
        db,
        event="action.confirmed",
        conversation_id=action.conversation_id,
        action_id=action.id,
        actor="user",
        summary={"action_type": action.action_type, "idempotency_key": idempotency_key},
        status="confirmed",
    )
    return action


def cancel_action(db: Session, action_id: int) -> AgentAction:
    action = get_action(db, action_id)
    if not action:
        raise ActionConfirmError("action not found")
    try:
        transition_action(action.status, "cancelled")
    except InvalidActionTransition as exc:
        raise ActionConfirmError(str(exc)) from exc
    action.status = "cancelled"
    action.confirm_token = None
    action.updated_at = _utc_now()
    db.commit()
    db.refresh(action)
    write_audit(
        db,
        event="action.cancelled",
        conversation_id=action.conversation_id,
        action_id=action.id,
        actor="user",
        status="cancelled",
    )
    return action


def expire_stale_actions(db: Session) -> int:
    now = _utc_now()
    rows = (
        db.query(AgentAction)
        .filter(AgentAction.status == "proposed")
        .filter(AgentAction.token_expires_at.isnot(None))
        .filter(AgentAction.token_expires_at < now)
        .all()
    )
    for action in rows:
        _force_status(db, action, "expired")
    return len(rows)


def mark_action_status(
    db: Session,
    action_id: int,
    target: str,
    *,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    deployment_id: int | None = None,
) -> AgentAction:
    action = get_action(db, action_id)
    if not action:
        raise ActionConfirmError("action not found")
    action.status = transition_action(action.status, target)
    action.updated_at = _utc_now()
    if result is not None:
        action.result_json = json.dumps(redact_value(result), ensure_ascii=False, default=str)
    if error is not None:
        action.error = redact_value(error)
    if deployment_id is not None:
        action.deployment_id = deployment_id
    db.commit()
    db.refresh(action)
    return action


def _force_status(db: Session, action: AgentAction, target: str) -> None:
    try:
        action.status = transition_action(action.status, target)
    except InvalidActionTransition:
        action.status = target
    action.confirm_token = None
    action.updated_at = _utc_now()
    db.commit()


def to_action_response(
    action: AgentAction,
    *,
    include_token: bool = False,
    raw_token: str | None = None,
) -> dict[str, Any]:
    params = json.loads(action.params_json or "{}")
    result = json.loads(action.result_json or "{}") if action.result_json else {}
    payload = {
        "id": action.id,
        "conversation_id": action.conversation_id,
        "action_type": action.action_type,
        "status": action.status,
        "params": redact_value(params),
        "params_hash": action.params_hash,
        "warnings": result.get("warnings", []),
        "result": redact_value(result),
        "error": action.error,
        "deployment_id": action.deployment_id,
        "token_expires_at": action.token_expires_at.isoformat() if action.token_expires_at else None,
        "created_at": action.created_at.isoformat() if action.created_at else None,
    }
    if include_token:
        payload["confirm_token"] = raw_token
    return payload


def to_conversation_response(conversation: AgentConversation) -> dict[str, Any]:
    return {
        "id": conversation.id,
        "title": conversation.title,
        "status": conversation.status,
        "created_at": conversation.created_at.isoformat() if conversation.created_at else None,
        "updated_at": conversation.updated_at.isoformat() if conversation.updated_at else None,
    }


def to_message_response(message: AgentMessage) -> dict[str, Any]:
    payload = json.loads(message.payload) if message.payload else None
    return {
        "id": message.id,
        "conversation_id": message.conversation_id,
        "role": message.role,
        "content": message.content,
        "event_type": message.event_type,
        "payload": payload,
        "created_at": message.created_at.isoformat() if message.created_at else None,
    }


def to_event_response(event: AgentEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "conversation_id": event.conversation_id,
        "event_type": event.event_type,
        "payload": json.loads(event.payload or "{}"),
        "created_at": event.created_at.isoformat() if event.created_at else None,
    }
