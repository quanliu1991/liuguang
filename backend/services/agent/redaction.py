from __future__ import annotations

import copy
import re
from typing import Any

# 词素包含匹配：覆盖组合前缀键（VLLM_API_KEY / X-API-Key / SSH_PRIVATE_KEY 等），
# 全等匹配会让这些键原样穿透进 Agent 上下文和事件流
SECRET_KEY_STEMS = (
    "api_key",
    "apikey",
    "api-key",
    "ssh_key",
    "ssh-key",
    "ssh_password",
    "ssh-password",
    "private_key",
    "privatekey",
    "password",
    "consul_token",
    "authorization",
    "codex_api_key",
    "token",
    "secret",
)

_REDACTED = "[REDACTED]"
# 明确不脱敏的键：confirm_token 是一次性确认凭据（10 分钟过期、用后即焚），
# 必须原样发给前端才能完成确认；params_hash 是无敏感内容的校验摘要
REDACT_ALLOWLIST = {"confirm_token", "token_expires_at", "params_hash"}
_SECRET_TEXT_RE = re.compile(
    r"(?i)(api[_-]?key|authorization|bearer|token|password|ssh[_-]?key|consul[_-]?token)"
    r"\s*[:=]\s*(?:bearer\s+)?\S+"
)
# PEM 私钥块（多行）——yaml_content / get_logs 返回的不可信内容兜底
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.|\n)*?-----END [A-Z ]*PRIVATE KEY-----"
)


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, inner in value.items():
            key_lower = str(key).lower()
            if key_lower in REDACT_ALLOWLIST:
                redacted[key] = copy.deepcopy(inner)
            elif any(stem in key_lower for stem in SECRET_KEY_STEMS):
                redacted[key] = _REDACTED
            else:
                redacted[key] = redact_value(inner)
        return redacted
    if isinstance(value, list):
        return [redact_value(item) for item in list(value)]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    if isinstance(value, str):
        text = _PEM_BLOCK_RE.sub(f"[REDACTED PEM PRIVATE KEY]", value)
        return _SECRET_TEXT_RE.sub(lambda _match: f"{_match.group(1)}={_REDACTED}", text)
    return copy.deepcopy(value) if value is not None and not isinstance(value, (int, float, bool)) else value
