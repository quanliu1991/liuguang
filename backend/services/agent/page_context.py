from __future__ import annotations

from typing import Any

from services.agent.redaction import SECRET_KEY_STEMS, redact_value

ALLOWED_CONTEXT_KEYS = {"route", "selected_ids", "selected_label", "public_status", "title"}

# 人类可读的选中标签上限：防止超长文本把 prompt 撑爆，也便于存储
MAX_SELECTED_LABEL_CHARS = 200


def _is_secret_key(key: str) -> bool:
    key_lower = str(key).lower()
    return any(stem in key_lower for stem in SECRET_KEY_STEMS)


def sanitize_page_context(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in ALLOWED_CONTEXT_KEYS:
            continue
        if key == "selected_label":
            text = value if isinstance(value, str) else str(value) if value is not None else ""
            text = text.strip()
            if not text:
                continue
            if len(text) > MAX_SELECTED_LABEL_CHARS:
                text = text[:MAX_SELECTED_LABEL_CHARS] + "…"
            cleaned[key] = redact_value(text)
            continue
        if isinstance(value, dict):
            nested = {
                nested_key: nested_value
                for nested_key, nested_value in value.items()
                if not _is_secret_key(nested_key)
            }
            cleaned[key] = redact_value(nested)
        else:
            cleaned[key] = redact_value(value)
    return cleaned
