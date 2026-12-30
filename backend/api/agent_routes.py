from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from api.agent import (
    ActionCancelRequest,
    ActionConfirmError,
    ActionConfirmRequest,
    ConversationCreate,
    MessageCreate,
    cancel_action,
    apply_conversation_title,
    create_conversation,
    delete_conversation,
    expire_stale_actions,
    get_action,
    get_conversation,
    list_conversations,
    list_events,
    list_messages,
    to_action_response,
    to_conversation_response,
    to_event_response,
    to_message_response,
)
from database.models import SessionLocal
from services.agent.action_executor import ActionExecutor, ActionExecutorError
from services.agent.orchestrator import AgentOrchestrator

logger = logging.getLogger(__name__)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _orchestrator(request: Request) -> AgentOrchestrator:
    orch = getattr(request.app.state, "orchestrator", None)
    if orch is None:
        raise HTTPException(500, "agent orchestrator is not configured")
    return orch


def _executor(request: Request) -> ActionExecutor:
    executor = getattr(request.app.state, "executor", None)
    if executor is None:
        raise HTTPException(500, "agent executor is not configured")
    return executor


def create_agent_router() -> APIRouter:
    router = APIRouter(prefix="/api/agent", tags=["agent"])

    @router.get("/conversations")
    def api_list_conversations(db: Session = Depends(get_db)):
        return [to_conversation_response(item) for item in list_conversations(db)]

    @router.post("/conversations")
    def api_create_conversation(data: ConversationCreate, db: Session = Depends(get_db)):
        conversation = create_conversation(db, title=data.title)
        return to_conversation_response(conversation)

    @router.delete("/conversations/{conversation_id}")
    def api_delete_conversation(conversation_id: int, db: Session = Depends(get_db)):
        try:
            deleted = delete_conversation(db, conversation_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if not deleted:
            raise HTTPException(404, "conversation not found")
        return {"id": conversation_id, "status": "deleted"}

    @router.get("/conversations/{conversation_id}")
    def api_get_conversation(conversation_id: int, db: Session = Depends(get_db)):
        conversation = get_conversation(db, conversation_id)
        if not conversation:
            raise HTTPException(404, "conversation not found")
        return {
            **to_conversation_response(conversation),
            "messages": [to_message_response(item) for item in list_messages(db, conversation_id)],
            "events": [to_event_response(item) for item in list_events(db, conversation_id)],
        }

    @router.get("/conversations/{conversation_id}/messages")
    def api_list_messages(conversation_id: int, after_id: int = 0, db: Session = Depends(get_db)):
        if not get_conversation(db, conversation_id):
            raise HTTPException(404, "conversation not found")
        return [to_message_response(item) for item in list_messages(db, conversation_id, after_id=after_id)]

    @router.get("/conversations/{conversation_id}/events")
    def api_list_events(conversation_id: int, after_id: int = 0, db: Session = Depends(get_db)):
        if not get_conversation(db, conversation_id):
            raise HTTPException(404, "conversation not found")
        return [to_event_response(item) for item in list_events(db, conversation_id, after_id=after_id)]

    @router.get("/conversations/{conversation_id}/actions")
    def api_list_actions(conversation_id: int, db: Session = Depends(get_db)):
        """列出会话下的全部动作（含 proposed/confirmed/succeeded/failed/expired/cancelled）。

        前端刷新页面后从此处恢复提案卡片；confirm_token 已在 confirm/cancel 时清空，
        过期未确认的动作 token 不可恢复（需重新发起）。
        """
        from api.agent import list_actions, to_action_response

        if not get_conversation(db, conversation_id):
            raise HTTPException(404, "conversation not found")
        return [to_action_response(a) for a in list_actions(db, conversation_id)]

    @router.post("/conversations/{conversation_id}/messages")
    async def api_send_message(
        conversation_id: int,
        data: MessageCreate,
        request: Request,
        db: Session = Depends(get_db),
    ):
        conversation = get_conversation(db, conversation_id)
        if not conversation:
            raise HTTPException(404, "conversation not found")
        if apply_conversation_title(conversation, data.content):
            db.commit()
        orch = _orchestrator(request)
        try:
            if getattr(request.app.state, "run_inline", False):
                await orch.handle_user_message(
                    db,
                    conversation_id,
                    data.content,
                    page_context=data.page_context,
                    form_draft=data.form_draft,
                )
            else:
                # 预检查忙态：后台任务里的 ValueError 只会被记日志，
                # 不预检的话第二条消息会被静默丢弃（不落库、无 409）
                if conversation.status == "running" or orch.is_busy(conversation_id):
                    raise ValueError("conversation already has a running turn")
                asyncio.create_task(
                    _run_turn_task(
                        orch,
                        conversation_id,
                        data.content,
                        data.page_context,
                        data.form_draft,
                    )
                )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conversation = get_conversation(db, conversation_id)
        return to_conversation_response(conversation)

    @router.get("/conversations/{conversation_id}/stream")
    async def api_stream_events(
        conversation_id: int,
        request: Request,
        after_id: int = 0,
        db: Session = Depends(get_db),
    ):
        if not get_conversation(db, conversation_id):
            raise HTTPException(404, "conversation not found")
        session_factory = getattr(request.app.state, "session_factory", SessionLocal)

        async def event_publisher():
            last_id = after_id
            idle_rounds = 0
            idle_seconds = 0.0
            idle_timeout = float(getattr(request.app.state, "sse_idle_timeout", 300.0))
            while True:
                if await request.is_disconnected():
                    return
                # 应用关机中：立即结束 SSE，避免阻塞 uvicorn graceful shutdown
                if getattr(request.app.state, "shutting_down", False):
                    return
                stream_db = session_factory()
                try:
                    rows = list_events(stream_db, conversation_id, after_id=last_id)
                    for row in rows:
                        last_id = row.id
                        idle_rounds = 0
                        idle_seconds = 0.0
                        payload = to_event_response(row)
                        yield f"id: {row.id}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    # Keep the SSE socket alive across turns; close after long idle
                    # so clients (and TestClient) can release the connection.
                    idle_rounds += 1
                    if idle_rounds % 20 == 0:
                        yield ": ping\n\n"
                finally:
                    stream_db.close()
                await asyncio.sleep(0.25)
                idle_seconds += 0.25
                if idle_seconds >= idle_timeout:
                    return

        return StreamingResponse(event_publisher(), media_type="text/event-stream")

    @router.post("/actions/{action_id}/confirm")
    def api_confirm_action(
        action_id: int,
        data: ActionConfirmRequest,
        request: Request,
        db: Session = Depends(get_db),
    ):
        from api.agent import confirm_action, append_event

        expire_stale_actions(db)
        try:
            action = confirm_action(db, action_id, data.confirm_token, data.idempotency_key)
            executed = _executor(request).execute(db, action.id)
        except ActionConfirmError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ActionExecutorError as exc:
            raise HTTPException(409, str(exc)) from exc
        payload = to_action_response(executed)
        append_event(db, executed.conversation_id, "action.status", payload)
        return payload

    @router.post("/actions/{action_id}/cancel")
    def api_cancel_action(action_id: int, data: ActionCancelRequest, db: Session = Depends(get_db)):
        from api.agent import append_event

        del data
        try:
            action = cancel_action(db, action_id)
        except ActionConfirmError as exc:
            raise HTTPException(400, str(exc)) from exc
        payload = to_action_response(action)
        append_event(db, action.conversation_id, "action.status", payload)
        return payload

    @router.get("/actions/{action_id}")
    def api_get_action(action_id: int, db: Session = Depends(get_db)):
        action = get_action(db, action_id)
        if not action:
            raise HTTPException(404, "action not found")
        return to_action_response(action)

    return router


async def _run_turn_task(
    orch: AgentOrchestrator,
    conversation_id: int,
    content: str,
    page_context: dict[str, Any] | None,
    form_draft: dict[str, Any] | None,
) -> None:
    db = SessionLocal()
    try:
        await orch.handle_user_message(
            db,
            conversation_id,
            content,
            page_context=page_context,
            form_draft=form_draft,
        )
    except Exception:
        logger.exception("agent turn task failed conversation_id=%s", conversation_id)
    finally:
        db.close()
