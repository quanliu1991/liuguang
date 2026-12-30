from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from api.agent import (
    append_event,
    create_conversation as persist_conversation,
    create_message,
    get_conversation,
    propose_action,
    to_action_response,
    touch_conversation,
    write_audit,
)
from services.agent.codex_runtime import CodexEvent, CodexRuntime, FakeCodexRuntime
from services.agent.page_context import sanitize_page_context
from services.agent.redaction import redact_value
from database.models import SessionLocal
from services.agent.tools.registry import PROPOSAL_TOOLS, ToolError, invoke_tool

logger = logging.getLogger(__name__)


def recover_stale_conversations(db: Session) -> int:
    """进程重启恢复：把残留 running 的会话重置为 error。

    turn 进行中进程挂掉 → DB 停留 running 且 _busy 已空，重启后
    conversation.status == "running" 检查会永久拒绝新消息。
    """
    from database.models import AgentConversation

    rows = (
        db.query(AgentConversation)
        .filter(AgentConversation.status == "running")
        .all()
    )
    for conv in rows:
        conv.status = "error"
        conv.updated_at = datetime.utcnow()
    if rows:
        db.commit()
    return len(rows)


class AgentOrchestrator:
    def __init__(self, runtime: CodexRuntime | None = None) -> None:
        self.runtime = runtime or FakeCodexRuntime()
        self._busy: set[int] = set()

    def is_busy(self, conversation_id: int) -> bool:
        """请求线程的忙态预检（非权威——真正的互斥在 handle_user_message）。"""
        return conversation_id in self._busy

    async def create_conversation(self, db: Session, title: str = "新对话"):
        return persist_conversation(db, title=title)

    async def handle_user_message(
        self,
        db: Session,
        conversation_id: int,
        content: str,
        page_context: dict[str, Any] | None = None,
        form_draft: dict[str, Any] | None = None,
    ) -> None:
        conversation = get_conversation(db, conversation_id)
        if not conversation:
            raise ValueError("conversation not found")
        if conversation_id in self._busy or conversation.status == "running":
            raise ValueError("conversation already has a running turn")

        safe_context = sanitize_page_context(page_context)
        create_message(db, conversation_id, role="user", content=content, event_type="user.message")
        append_event(db, conversation_id, "turn.started", {"content": content, "page_context": safe_context})
        touch_conversation(db, conversation_id, status="running")
        self._busy.add(conversation_id)
        prompt = self._build_prompt(content, safe_context, form_draft)
        try:
            thread_id = await self.runtime.ensure_thread(str(conversation_id))
            conversation.codex_thread_id = thread_id
            db.commit()
            assistant_chunks: list[str] = []

            async def execute_tool(name: str, arguments: dict) -> Any:
                # 工具里的 SSH（例如全机搜模型）是同步的。放在事件循环里会堵住
                # 唯一的 uvicorn worker，前端 15 秒轮询就会报 timeout of 15000ms exceeded。
                def run() -> Any:
                    tool_db = SessionLocal()
                    try:
                        return self._run_allowlisted_tool(tool_db, conversation_id, name, arguments)
                    finally:
                        tool_db.close()

                return await asyncio.to_thread(run)

            async for event in self.runtime.run_turn(
                thread_id,
                prompt,
                page_context=safe_context,
                execute_tool=execute_tool,
            ):
                await self._handle_runtime_event(db, conversation_id, event, assistant_chunks)
            if assistant_chunks:
                create_message(
                    db,
                    conversation_id,
                    role="assistant",
                    content="".join(assistant_chunks),
                    event_type="message.completed",
                )
            append_event(db, conversation_id, "turn.completed", {})
            touch_conversation(db, conversation_id, status="idle")
        except Exception as exc:
            # session 可能已处于 failed 事务状态（工具执行 flush 期 IntegrityError 等），
            # 不 rollback 的话 append_event 内部的 commit 会抛 PendingRollbackError，
            # 导致 turn.failed 审计写不进、conversation 永久停留 running
            try:
                db.rollback()
            except Exception:
                pass
            try:
                append_event(db, conversation_id, "turn.failed", {"error": str(exc)})
                touch_conversation(db, conversation_id, status="error")
                write_audit(
                    db,
                    event="turn.failed",
                    conversation_id=conversation_id,
                    actor="system",
                    summary={"error": str(exc)},
                    status="error",
                )
            except Exception as persist_exc:
                logger.error("记录 turn 失败状态时出错 conversation=%s: %s", conversation_id, persist_exc)
        finally:
            self._busy.discard(conversation_id)

    def _build_prompt(
        self,
        content: str,
        page_context: dict[str, Any],
        form_draft: dict[str, Any] | None,
    ) -> str:
        parts = [
            "You are the LiuGuang deployment assistant.",
            "Use only allowlisted tools. Never run shell or SSH.",
            f"User request: {content}",
            f"Page context: {json.dumps(page_context, ensure_ascii=False)}",
        ]
        if form_draft:
            parts.append(f"Referenced form draft: {json.dumps(redact_value(form_draft), ensure_ascii=False)}")
        return "\n".join(parts)

    def _run_allowlisted_tool(
        self,
        db: Session,
        conversation_id: int,
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        try:
            result = invoke_tool(db, name, arguments)
        except ToolError as exc:
            message = str(exc)
            # 未授权工具仍整轮失败；查不到部署这类错误回给模型继续答。
            if "is not allowed" in message:
                raise ValueError(message) from exc
            return {"ok": False, "error": message}
        if name in PROPOSAL_TOOLS and isinstance(result, dict) and "action_type" in result:
            action, raw_token = propose_action(
                db,
                conversation_id=conversation_id,
                action_type=result["action_type"],
                params=result["params"],
                warnings=result.get("warnings"),
            )
            append_event(
                db,
                conversation_id,
                "action.proposed",
                to_action_response(action, include_token=True, raw_token=raw_token),
            )
        return result

    async def _handle_runtime_event(
        self,
        db: Session,
        conversation_id: int,
        event: CodexEvent,
        assistant_chunks: list[str],
    ) -> None:
        if event.type == "message.delta":
            if event.text:
                assistant_chunks.append(event.text)
            append_event(db, conversation_id, "message.delta", {"text": event.text or ""})
            return
        if event.type == "message.completed":
            if event.text:
                assistant_chunks.append(event.text)
            append_event(db, conversation_id, "message.completed", {"text": event.text or ""})
            return
        if event.type == "tool.call":
            append_event(
                db,
                conversation_id,
                "tool.started",
                {"tool_name": event.tool_name, "arguments": event.tool_args},
            )
            write_audit(
                db,
                event="tool.started",
                conversation_id=conversation_id,
                actor="agent",
                tool_name=event.tool_name,
                summary=event.tool_args,
            )
            result = self._run_allowlisted_tool(
                db,
                conversation_id,
                event.tool_name or "",
                event.tool_args,
            )
            append_event(
                db,
                conversation_id,
                "tool.completed",
                {"tool_name": event.tool_name, "result": result},
            )
            return
        if event.type == "tool.started":
            append_event(
                db,
                conversation_id,
                "tool.started",
                {"tool_name": event.tool_name, "arguments": event.tool_args},
            )
            write_audit(
                db,
                event="tool.started",
                conversation_id=conversation_id,
                actor="agent",
                tool_name=event.tool_name,
                summary=event.tool_args,
            )
            return
        if event.type == "tool.completed":
            append_event(
                db,
                conversation_id,
                "tool.completed",
                {"tool_name": event.tool_name, "result": event.output},
            )
            return
        append_event(db, conversation_id, event.type, {"text": event.text, "tool_name": event.tool_name})
