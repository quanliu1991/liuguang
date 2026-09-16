from __future__ import annotations

from typing import Any

from services.agent.redaction import SECRET_KEYS, redact_value

ALLOWED_CONTEXT_KEYS = {"route", "selected_ids", "public_status", "title"}


def sanitize_page_context(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in ALLOWED_CONTEXT_KEYS:
            continue
        if isinstance(value, dict):
            nested = {
                nested_key: nested_value
                for nested_key, nested_value in value.items()
                if str(nested_key).lower() not in SECRET_KEYS
            }
            cleaned[key] = redact_value(nested)
        else:
            cleaned[key] = redact_value(value)
    return cleaned
