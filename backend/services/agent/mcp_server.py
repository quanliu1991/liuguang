"""Stdio MCP server exposing LiuGuang allowlisted tools to Codex."""
from __future__ import annotations

import json
import sys

from database.models import SessionLocal, init_db
from services.agent.tools.registry import TOOL_HANDLERS, ToolError, invoke_tool


def _handle(method: str, params: dict) -> dict:
    if method == "initialize":
        return {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "liuguang-agent", "version": "0.0.3"},
        }
    if method == "tools/list":
        tools = []
        for name in sorted(TOOL_HANDLERS):
            tools.append(
                {
                    "name": name,
                    "description": f"LiuGuang allowlisted tool {name}",
                    "inputSchema": {"type": "object"},
                }
            )
        return {"tools": tools}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        db = SessionLocal()
        try:
            result = invoke_tool(db, name, arguments)
            # default=str：兼容工具返回值里的 datetime / Decimal / UUID
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}]}
        except ToolError as exc:
            return {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        finally:
            db.close()
    raise ValueError(f"unsupported method {method}")


def main() -> None:
    init_db()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req_id = None
        try:
            request = json.loads(raw)
            req_id = request.get("id") if isinstance(request, dict) else None
            result = _handle(request.get("method"), request.get("params") or {})
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\n")
        except Exception as exc:
            sys.stdout.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": str(exc)},
                    }
                )
                + "\n"
            )
        sys.stdout.flush()


if __name__ == "__main__":
    main()
