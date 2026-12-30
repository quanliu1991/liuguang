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
REDACT_ALLOWLIST = {
    "confirm_token",
    "token_expires_at",
    "params_hash",
    "has_api_key",
    "api_key_masked",
    "api_key_hint",
}
_SECRET_TEXT_RE = re.compile(
    r"(?i)(api[_-]?key|authorization|bearer|token|password|ssh[_-]?key|consul[_-]?token)"
    r"\s*[:=]\s*(?:bearer\s+)?\S+"
)
# PEM 私钥块（多行）——yaml_content / get_logs 返回的不可信内容兜底
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.|\n)*?-----END [A-Z ]*PRIVATE KEY-----"
)

# R5（v0.0.6）：「用户/主机 + 换行 + 裸密码」形态。证据：消息 98
# 「添加服务器10.20.152.134 <NL> root <NL> 6@58_SUIVZXrRNev」——root 密码
# 永久明文留在 agent_messages / 审计里。只匹配高置信场景：
# 特权用户名单独成行时，打码紧随其后符合强口令特征的下一行（宁漏勿误）。
_BARE_STRONG_SECRET_RE = re.compile(
    # 至少 10 位、含字母数字与符号三类中的两类，无空格：强口令特征
    r"^(?=[^\s]{10,64}$)(?=(?:.*[A-Za-z]){3,})(?=.*\d.*\d|.*[^A-Za-z0-9].*[^A-Za-z0-9])[^\s]*$"
)


def _redact_bare_secrets_after_context(text: str) -> str:
    """凭据语境行（密码/password）之后紧跟的裸口令行打码。

    匹配「当前行是弱语境（IP/用户名行，出现在密码引导行之前一行）」过于激进；
    采用保守两步：仅当某行含「密码/password/口令」引导词时，打码同一行其后的
    裸 token；以及「root/admin 等特权用户名单独成行」时，打码紧随其后且符合
    强口令特征的下一行（消息 98 的确切形态）。
    """
    lines = text.split("\n")
    out: list[str] = []
    privileged_user_line = re.compile(r"(?i)^\s*(root|admin|administrator|ubuntu|centos|qjsys)\s*$")
    for i, line in enumerate(lines):
        out.append(line)
        if privileged_user_line.match(line):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            # 下一行是强口令且不是新的指令/普通句子 → 打码
            if nxt and _BARE_STRONG_SECRET_RE.match(nxt.strip()):
                out.append(_REDACTED)
                lines[i + 1] = ""  # 防止重复处理
    return "\n".join(out)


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
        text = _PEM_BLOCK_RE.sub("[REDACTED PEM PRIVATE KEY]", value)
        text = _SECRET_TEXT_RE.sub(lambda _match: f"{_match.group(1)}={_REDACTED}", text)
        return _redact_bare_secrets_after_context(text)
    return copy.deepcopy(value) if value is not None and not isinstance(value, (int, float, bool)) else value
