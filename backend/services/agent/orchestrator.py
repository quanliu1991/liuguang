from __future__ import annotations

import json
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
from services.agent.tools.registry import PROPOSAL_TOOLS, ToolError, invoke_tool


class AgentOrchestrator:
    def __init__(self, runtime: CodexRuntime | None = None) -> None:
        self.runtime = runtime or FakeCodexRuntime()
        self._busy: set[int] = set()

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
                return self._run_allowlisted_tool(db, conversation_id, name, arguments)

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
            raise ValueError(str(exc)) from exc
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
