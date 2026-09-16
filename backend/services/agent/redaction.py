from __future__ import annotations

import copy
import re
from typing import Any

SECRET_KEYS = {
    "api_key",
    "ssh_key",
    "ssh_password",
    "consul_token",
    "password",
    "token",
    "authorization",
    "codex_api_key",
    "secret",
}

_REDACTED = "[REDACTED]"
_SECRET_TEXT_RE = re.compile(
    r"(?i)(api[_-]?key|authorization|bearer|token|password|ssh[_-]?key|consul[_-]?token)"
    r"\s*[:=]\s*(?:bearer\s+)?\S+"
)


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, inner in value.items():
            if str(key).lower() in SECRET_KEYS:
                redacted[key] = _REDACTED
            else:
                redacted[key] = redact_value(inner)
        return redacted
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    if isinstance(value, str):
        return _SECRET_TEXT_RE.sub(lambda _match: f"{_match.group(1)}={_REDACTED}", value)
    return copy.deepcopy(value) if value is not None and not isinstance(value, (int, float, bool)) else value
