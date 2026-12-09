#!/usr/bin/env python3
"""流量与证据脱敏：任何黑盒工件落盘前必须先过本模块。

设计红线：脱敏发生在落盘之前，而不是落盘后的日志过滤。header 名保留、
值替换为固定标记；URL userinfo 直接剔除；body 先做 JSON 键级脱敏，再做
通用令牌模式替换。`contains_secret` 用于验收阶段的物理扫描负例。
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "<redacted>"
SENSITIVE_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key",
    "api-key", "x-auth-token", "x-access-token", "x-session-token", "token",
    "secret", "password", "passwd", "session", "sessionid", "csrf-token",
    "x-csrf-token", "x-xsrf-token",
})
SENSITIVE_WORDS = (
    "password", "passwd", "secret", "token", "api_key", "apikey", "access_key",
    "private_key", "credential", "cookie", "session",
)
_SENSITIVE_KEY = re.compile(
    r"(?i)(?:password|passwd|secret|api[_-]?key|access[_-]?key|private[_-]?key|credential|cookie|(?:access|refresh|auth|bearer|id|api|oauth|secret|session|csrf|xsrf|bot|client|personal[_-]?access|user|device)[_-]?token)"
)


def _is_sensitive_key_value(key: Any, value: Any) -> bool:
    """敏感键判定：保留 token 用量/计数/会计字段及纯数字 `token`，仅拦截真实认证令牌键。"""
    key_str = str(key).strip()
    if _SENSITIVE_KEY.search(key_str):
        return True
    if key_str.lower() == "token":
        if isinstance(value, str):
            stripped = value.strip()
            return bool(stripped) and not stripped.isdigit()
        return False
    return False
_TOKEN_PATTERNS = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key)\s*[=:]\s*[^\s,;&\"']{3,}"),
)


def redact_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """返回新字典：敏感 header 值替换为标记，其余保持原值。"""
    result: dict[str, str] = {}
    for name, value in dict(headers or {}).items():
        text = str(value)
        if str(name).strip().lower() in SENSITIVE_HEADERS or _is_sensitive_key_value(name, value):
            result[str(name)] = REDACTED
        else:
            result[str(name)] = redact_text(text)
    return result


def redact_url(url: str) -> str:
    """剔除 userinfo，脱敏敏感 query 值；解析失败时退回文本级脱敏。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return redact_text(url)
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    pairs = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        pairs.append((key, REDACTED if _is_sensitive_key_value(key, value) else redact_text(value)))
    return urlunsplit((parsed.scheme, netloc, redact_text(parsed.path), urlencode(pairs), ""))


def redact_text(text: str) -> str:
    """替换常见令牌/密码模式；不改变非敏感内容。"""
    result = str(text)
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub(REDACTED, result)
    return result


def redact_json(value: Any, *, depth: int = 0) -> Any:
    """JSON 键级脱敏：敏感键的值整体替换，其他字符串做令牌替换。"""
    if depth > 12:
        return REDACTED
    if isinstance(value, dict):
        return {
            str(key): (REDACTED if _is_sensitive_key_value(key, item) else redact_json(item, depth=depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_json(item, depth=depth + 1) for item in value[:200]]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_body(body: bytes | str | None, *, limit: int = 64 * 1024) -> tuple[str, str | None]:
    """返回 (原始内容 SHA-256, 脱敏后预览)。超限只保留截断预览。"""
    import hashlib

    if body is None:
        raw = b""
    elif isinstance(body, bytes):
        raw = body
    else:
        raw = body.encode("utf-8", errors="replace")
    digest = hashlib.sha256(raw).hexdigest()
    if not raw:
        return digest, None
    text = raw[:limit].decode("utf-8", errors="replace")
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return digest, redact_text(text)
        rendered = json.dumps(redact_json(parsed), ensure_ascii=False, sort_keys=True)
        return digest, rendered[:limit]
    return digest, redact_text(text)[:limit]


def contains_secret(text: str) -> bool:
    """验收用：判断文本中是否仍存在未脱敏的高置信度凭据。"""
    return any(pattern.search(text) for pattern in _TOKEN_PATTERNS)
