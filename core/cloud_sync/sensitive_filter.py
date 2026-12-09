#!/usr/bin/env python3
"""Sensitive data scanning, redaction, and secret shape validation for cloud sync."""
from __future__ import annotations

import datetime as _datetime
import json
import logging
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from core.cloud_sync.cloud_schema import validate_pull_response
from core.secure_atomic import reject_symlink_components

logger = logging.getLogger(__name__)

class SensitiveSyncError(ValueError):
    """拒绝把含疑似凭据的知识记录发送到云端；普通源码证据允许按 scope 同步。"""


# DOC-211：云端同步内容策略（用户级 ~/.bugx/cloud-config.json）。
SYNC_DETAIL_MODES = ("full", "summary")
SENSITIVE_POLICIES = ("block", "redact", "allow")
SYNC_SCOPE_DEFAULTS = ("all", "project", "global")
SYNC_POLICY_VOCABS: dict[str, tuple[str, ...]] = {
    "sync_detail_mode": SYNC_DETAIL_MODES,
    "sensitive_policy": SENSITIVE_POLICIES,
    "sync_scope_default": SYNC_SCOPE_DEFAULTS,
}
# DOC-211 G4：block 档失败信息必须出示配置出口（仅在出网侧闸追加）。
_SENSITIVE_EXIT_HINTS = (
    "\n可选项：① bugx cloud sync --detail-mode summary（不上传代码/详情）\n"
    "        ② bugx config set cloud.sensitive_policy redact（按命中脱敏后上传）\n"
    "        ③ bugx config set cloud.sensitive_policy allow（原样上传，留审计）"
)
_REDACT_UNUSABLE_HINT = (
    "；该形态 redact 不适用，可移除该内容，或 "
    "bugx config set cloud.sensitive_policy allow（原样上传，留审计）"
)



_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cloud_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN [^-]{0,40}PRIVATE KEY-----")),
    # PE-20261004-005B：值部分不含点/冒号（文件路径:行号类散文不再误报），
    # 显式覆盖 "bearer <JWT/长token>"（旧式漏报）；≥16 字符保持口令/hex 检出。
    # PE-20261008-001：原子组禁止回溯 + 值段紧跟中文视为散文——派生 signature
    # 是 "{category}: {title}"（如 "authorization: write_text_atomic 的…"），
    # category 恰为敏感词且 title 以 ≥16 字符标识符开头，不构成凭据赋值；
    # 真凭据值后不会紧跟中文散文。
    # DOC-026：捕获命名分组 `key` / `prefix` / `value`，支持在脱敏时保留字段名，
    # 兼容 JSON `"key": "val"` 形态，并在诊断模式下豁免纯英文报错状态枚举。
    ("credential_assignment", re.compile(
        r"(?i)(?P<prefix>(?P<quote_k>[\"']?)\b(?P<key>api[_-]?key|secret|token|password|passwd|authorization|cookie)\b(?P=quote_k)"
        r"\s*[:=]\s*[\"']?(?:bearer\s+)?)"
        # 负向先行：值为源文件引用（路径 + 源码扩展名 [+ :行号]）时不算凭据
        r"(?![A-Za-z0-9_./-]*\.(?:py|js|ts|go|md|sql|json|ya?ml|txt|sh|rb|java|toml|cfg|ini|lock|whl|gemspec)\b(?::\d+)?)"
        r"(?P<value>(?>[A-Za-z0-9+/=_\-]{16,}))(?!\s*[\u4e00-\u9fff])"
    )),
)

# DOC-026：纯英文报错枚举白名单（无数字/高熵/密钥前缀，且不适用于口令类键），
# 避免 "token: context_length_exceeded"、"authorization: unsupported_grant_type" 等排查关键信息被误抹。
_DIAGNOSTIC_ASSIGN_VALUE_RE = re.compile(
    r"^(?!sk-|akia|asia|gh[pousr]_|eyj|xox)[a-z]+(?:[_-][a-z]+){1,6}$",
    re.IGNORECASE,
)
_DIAGNOSTIC_STATUS_ROOTS = (
    "exceeded", "expired", "invalid", "missing", "failed", "failure",
    "denied", "unsupported", "required", "disabled", "revoked",
    "mismatch", "timeout", "timed_out", "unavailable", "unknown",
    "truncated", "exhausted", "overflow", "rejected", "error", "blocked",
)
_PASSWORD_KEYS = frozenset({"password", "passwd", "pwd", "passphrase"})

# DOC-007 强化凭据与密码脱敏正则
_ADDITIONAL_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("ai_api_key", re.compile(r"(?i)\b(?:sk-ant|sk-proj|sk|kimi|moonshot|deepseek)-[a-zA-Z0-9_\-\.]{15,}\b"), "{{REDACTED_API_KEY}}"),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9_.\-~+/=]{20,}\b"), "Bearer {{REDACTED_TOKEN}}"),
    ("dsn_password", re.compile(r"(?i)(\b(?:postgres(?:ql)?|mysql|redis|rediss|mongo(?:db)?(?:\+srv)?|amqp|amqps)://[^:/@\s]+:)(.*?)(@[a-zA-Z0-9_\-\.:]+(?:/[^\s]*)?)"), r"\1[REDACTED_PASSWORD]\3"),
)

# DOC-007 / DOC-026 用户主路径与用户名归一化正则（兼容 Windows 单/双反斜杠原生堆栈与 JSON 转义路径）
_PATH_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/(?:Users|home)/[a-zA-Z0-9_\-\.]+"), "~"),
    (re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}[A-Za-z0-9_\-\.]+"), "~"),
)

_SOURCE_CODE_PATTERN = re.compile(r"```([A-Za-z0-9_+\-]*)[ \t]*\n([\s\S]*?)```")
_DIAGNOSTIC_FENCE_LANGS = frozenset({
    "json", "jsonl", "traceback", "trace", "log", "logs",
    "text", "txt", "stderr", "stdout", "sh", "bash", "zsh",
    "shell", "console", "diff", "http", "yaml", "yml", "toml", "ini",
})
_BALANCED_FENCE_MAX_LINES = 40
_BALANCED_FENCE_MAX_CHARS = 2500


def _is_diagnostic_error_enum(key_name: str, value: str) -> bool:
    """Return True when credential_assignment captures a harmless English error enum."""
    lower_key = re.sub(r"[^a-z]", "", key_name.casefold())
    if lower_key in _PASSWORD_KEYS:
        return False
    if not _DIAGNOSTIC_ASSIGN_VALUE_RE.fullmatch(value):
        return False
    lowered_val = value.casefold()
    return any(root in lowered_val for root in _DIAGNOSTIC_STATUS_ROOTS)


def scan_sensitive_text(value: object, *, field: str) -> list[str]:
    """Return sensitive categories found in a wire field without returning values."""
    text = str(value or "")
    hits: list[str] = []
    for category, pattern in _SENSITIVE_PATTERNS:
        if category == "credential_assignment":
            matched = False
            for m in pattern.finditer(text):
                if not _is_diagnostic_error_enum(m.group("key"), m.group("value")):
                    matched = True
                    break
            if matched:
                hits.append(category)
        elif pattern.search(text):
            hits.append(category)
    return hits


def scan_wire_value(value: object, *, path: str, hits: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            scan_wire_value(item, path=f"{path}.{key}", hits=hits)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            scan_wire_value(item, path=f"{path}[{index}]", hits=hits)
    elif isinstance(value, str):
        hits.update(scan_sensitive_text(value, field=path))


def validate_knowledge_for_sync(lessons: list[dict[str, Any]] | None,
                                incidents: list[dict[str, Any]] | None, *,
                                policy: str = "block") -> None:
    """Fail closed before any nested knowledge field reaches the network."""
    if policy == "allow":
        return
    for kind, records in (("lesson", lessons or []), ("incident", incidents or [])):
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                raise SensitiveSyncError(f"{kind}[{index}] 不是对象，拒绝同步")
            hits: set[str] = set()
            scan_wire_value(record, path=f"{kind}[{index}]", hits=hits)
            if hits:
                raise_sensitive_hit(f"{kind}[{index}]", hits, policy=policy)


def raise_sensitive_hit(where: str, hits: set[str], *, policy: str = "block") -> None:
    categories = ", ".join(sorted(hits))
    if policy == "redact":
        raise SensitiveSyncError(
            f"{where} redact 脱敏后仍命中敏感规则({categories})，拒绝上传{_REDACT_UNUSABLE_HINT}")
    raise SensitiveSyncError(
        f"{where} 命中敏感信息规则({categories})，拒绝上传{_SENSITIVE_EXIT_HINTS}")


def validate_records_for_sync(records: dict[str, list[dict[str, Any]]], *,
                              policy: str = "block") -> None:
    """V2 push 前对全部五类记录做敏感扫描（DOC-211：policy=allow 时跳过）。"""
    if policy == "allow":
        return
    for kind, items in records.items():
        if kind == "patterns":
            validate_knowledge_for_sync(items, [], policy=policy)
        elif kind == "incidents":
            validate_knowledge_for_sync([], items, policy=policy)
        else:
            scan_kind(kind, items, policy=policy)


def scan_kind(kind: str, items: list[dict[str, Any]], *,
               policy: str = "block") -> None:
    for index, record in enumerate(items or []):
        if not isinstance(record, dict):
            raise SensitiveSyncError(f"{kind}[{index}] 不是对象，拒绝同步")
        hits: set[str] = set()
        scan_wire_value(record, path=f"{kind}[{index}]", hits=hits)
        if hits:
            raise_sensitive_hit(f"{kind}[{index}]", hits, policy=policy)


class RedactedTextResult(str):
    """Dual-mode text result: behaves as str (e.g. `assert 'x' in r`) and unpacks as `(str, list[str])`."""

    def __new__(cls, text: str, categories: list[str] | None = None):
        obj = super().__new__(cls, text)
        obj.categories = categories or []
        return obj

    def __iter__(self):
        yield str(self)
        yield self.categories


def _redact_fenced_blocks(
    text: str, *, mask_source: bool, source_policy: str, preserve_diagnostics: bool,
    redact_paths: bool = True,
) -> tuple[str, bool]:
    """Control Markdown fence redaction intensity.

    - ``mask_source=True`` / ``source_policy="strict"``: mask every fenced block.
    - ``source_policy="balanced"`` (default for diagnostics): keep short diagnostic
      fences (json/traceback/log/sh or short untagged error output) after secret+path
      redaction, while masking explicit programming-language source blocks or oversized blocks.
    """
    if not mask_source and source_policy != "balanced":
        return text, False

    redacted_any = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal redacted_any
        lang = (match.group(1) or "").strip()
        lang_key = lang.casefold()
        body = match.group(2) or ""
        if mask_source or source_policy == "strict":
            redacted_any = True
            return "[SOURCE_CODE_REDACTED]"
        if body.strip().startswith("[SOURCE_CODE_REDACTED"):
            return match.group(0)
        line_count = len(body.splitlines())
        is_diag_lang = lang_key in _DIAGNOSTIC_FENCE_LANGS
        is_short_untagged = (
            not lang_key
            and line_count <= _BALANCED_FENCE_MAX_LINES
            and len(body) <= _BALANCED_FENCE_MAX_CHARS
        )
        if is_diag_lang or is_short_untagged:
            cleaned_body = str(
                redact_sensitive_text(
                    body,
                    mask_source=False,
                    source_policy="none",
                    preserve_diagnostics=preserve_diagnostics,
                    redact_paths=redact_paths,
                )
            )
            return f"```{lang}\n{cleaned_body}```"
        redacted_any = True
        label = f"{lang}, {line_count} lines" if lang else f"{line_count} lines"
        return f"```{lang}\n[SOURCE_CODE_REDACTED ({label})]\n```"

    updated = _SOURCE_CODE_PATTERN.sub(_replace, text)
    return updated, redacted_any


def redact_sensitive_text(
    text: str,
    mask_source: bool = False,
    *,
    source_policy: str | None = None,
    preserve_diagnostics: bool = True,
    redact_paths: bool = True,
) -> RedactedTextResult:
    """DOC-211 / DOC-007 / DOC-026 / DOC-027 redact：按凭据形状与可配置强度替换敏感信息。

    支持三级过滤：
    - Level 1: 凭据/密钥硬过滤（API Keys, Bearer tokens, DSN passwords；保留赋值前缀，并在诊断模式下豁免无熵状态枚举与纯数字 token 计数）
    - Level 2: 系统路径与用户身份脱敏（``redact_paths=True`` 时将 Unix /Users|home/<name> 与 Windows C:\\Users\\<name> -> ~；商业化最小脱敏默认关闭以保留排障完整路径）
    - Level 3: 源码块过滤（``mask_source=True`` / ``source_policy="strict"`` 全遮蔽；
      ``source_policy="balanced"`` 保留短 json/traceback/log 诊断块并脱敏内部密钥；
      ``source_policy="none"`` 保留源码上下文，仅清洗凭据）
    """
    categories: list[str] = []
    out = text or ""

    effective_source_policy = source_policy or ("strict" if mask_source else "none")
    if effective_source_policy in {"balanced", "strict"} or mask_source:
        out, masked = _redact_fenced_blocks(
            out,
            mask_source=mask_source,
            source_policy=effective_source_policy,
            preserve_diagnostics=preserve_diagnostics,
            redact_paths=redact_paths,
        )
        if masked:
            categories.append("source_code")

    for category, pattern in _SENSITIVE_PATTERNS:
        if category == "credential_assignment":
            count = 0

            def _sub_assign(m: re.Match[str]) -> str:
                nonlocal count
                val = m.group("value")
                key_name = m.group("key")
                prefix_low = m.group("prefix").casefold()
                is_numeric_token = (
                    re.sub(r"[^a-z]", "", key_name.casefold()) in {"token", "tokens"}
                    and "bearer" not in prefix_low
                    and val.isdigit()
                )
                if preserve_diagnostics and (is_numeric_token or _is_diagnostic_error_enum(key_name, val)):
                    return m.group(0)
                count += 1
                return f"{m.group('prefix')}{{{{REDACTED_CREDENTIAL_ASSIGNMENT}}}}"

            out = pattern.sub(_sub_assign, out)
            if count:
                categories.append(category)
        else:
            replaced, count = pattern.subn("{{REDACTED_%s}}" % category.upper(), out)
            if count:
                categories.append(category)
                out = replaced

    for category, pattern, replacement in _ADDITIONAL_SECRET_PATTERNS:
        replaced, count = pattern.subn(replacement, out)
        if count:
            categories.append(category)
            out = replaced

    if redact_paths:
        for pattern, replacement in _PATH_REDACT_PATTERNS:
            replaced, count = pattern.subn(replacement, out)
            if count:
                categories.append("user_path")
                out = replaced

    return RedactedTextResult(out, sorted(set(categories)))


# DOC-009 D4：敏感键统一识别。键名先做 camelCase/分隔符归一（api-key /
# API_KEY / apiKey / x-api-key / secret_token 全部收敛到同一 normalized 形态），
# 再按「词级命中 / compact 后缀命中 / qualifier+token 组合命中」判定——
# 变体键名不漏，且 tokenizer/author 一类普通词键不会被整段误脱敏。
_SENSITIVE_KEY_WORDS = frozenset({
    "password", "passwd", "pwd", "passphrase", "secret", "secrets", "token",
    "credential", "credentials", "authorization", "authheader",
    "bearer", "cookie", "cookies", "apikey", "accesskey", "secretkey",
    "privatekey", "authtoken", "accesstoken", "refreshtoken", "sessionkey",
    "sessiontoken", "csrftoken", "xsrftoken",
})
_SENSITIVE_KEY_SUFFIXES = frozenset({
    "password", "passwd", "pwd", "passphrase", "secret", "token", "credential",
    "authorization", "bearer", "cookie", "apikey", "accesskey", "secretkey",
    "privatekey", "authtoken", "accesstoken", "refreshtoken", "sessionkey",
    "sessiontoken", "csrftoken", "xsrftoken", "authheader",
})
_SENSITIVE_KEY_QUALIFIERS = frozenset({
    "api", "access", "secret", "private", "refresh", "auth", "session",
    "csrf", "xsrf", "bearer", "pass",
    # 供应商名前缀 + key/token/secret 组合是凭据最常见落名（实测漏点：
    # 旧词表只认 api/access/…，导致 openai_key、github_token 原样出网）。
    "openai", "anthropic", "claude", "gemini", "google", "azure", "aws",
    "gcp", "github", "gitlab", "huggingface", "minimax", "kimi", "moonshot",
    "deepseek", "dashscope", "siliconflow", "together", "replicate",
    "stability", "elevenlabs", "slack", "discord", "telegram", "sendgrid",
    "mailgun", "twilio", "stripe", "shopify", "atlassian", "notion",
    "cloudflare", "vercel", "netlify", "supabase", "firebase", "npm", "pypi",
    "docker", "ssh", "pg", "mysql", "redis", "smtp", "imap",
})
_SENSITIVE_KEY_TOKENS = frozenset({
    "key", "keys", "token", "secret", "pwd",
})
_UNSET = object()
_TOKEN_TELEMETRY_WORDS = frozenset({
    "usage", "accounting", "details", "detail", "stats", "stat", "statistics",
    "summary", "breakdown", "count", "counts", "limit", "limits", "budget",
    "budgets", "method", "mode", "type", "rate", "cost", "costs", "delta",
    "window", "quota", "used", "saved", "consumed", "remaining", "metrics",
    "metric", "estimate", "estimated", "prompt", "completion", "input",
    "output", "cached", "reasoning", "total", "last", "scheduler", "worker",
    "billing", "model", "info", "data", "meta", "metadata", "report",
    "overview", "snapshot", "record",
})

_SENSITIVE_KEY_MARKER = "{{REDACTED_SENSITIVE_KEY}}"
_CYCLE_TRUNCATION_MARKER = "{{REDACTED_CYCLE_TRUNCATED}}"
_DEPTH_TRUNCATION_MARKER = "{{REDACTED_DEPTH_TRUNCATED}}"
#: 递归硬顶：循环引用与超深 JSON 到界即截断（哨兵值绝不出网），
#: 同时保证栈深度远小于解释器 recursion limit。
_MAX_REDACT_DEPTH = 64
#: 单次调用的容器节点访问预算，防共享子树（DAG 型）造成的指数级展开。
_MAX_REDACT_NODES = 1_000_000


# DOC-026 / DOC-027：全链路保留关联标识与 Token 用量/统计/会计键（诊断与同步模式均豁免，
# 仅对其嵌套字典/列表/字符串递归清洗真实凭据，绝不将用量计数抹成占位符）。
_DIAGNOSTIC_SAFE_KEYS = frozenset({
    "session_id", "session_ids", "tokens", "token_usage", "total_token_usage",
    "last_token_usage", "token_accounting", "token_details", "token_stats",
    "token_summary", "token_breakdown", "token_method", "token_limit",
    "token_budget", "token_count", "token_type", "prompt_tokens",
    "completion_tokens", "cached_tokens", "reasoning_tokens", "total_tokens",
    "input_tokens", "output_tokens", "max_tokens", "max_prompt_tokens",
    "tokens_consumed", "tokens_used", "tokens_saved", "tokens_remaining",
    "scheduler_tokens", "worker_sessions_tokens", "process_start_token",
    "error_token",
})
_DIAGNOSTIC_META_SUFFIXES = (
    "_present", "_configured", "_exists", "_enabled", "_disabled",
    "_count", "_counts", "_limit", "_limits", "_budget", "_budgets",
    "_method", "_mode", "_status", "_state", "_error", "_reason",
    "_length", "_expired", "_tokens", "_token_usage", "_usage",
    "_accounting", "_stats", "_details", "_summary", "_breakdown",
    "_saved", "_used", "_consumed", "_remaining", "_cost", "_rate",
)
_STRICT_ONLY_SECRET_KEYS = frozenset({
    "password", "passwd", "pwd", "passphrase", "secret", "apikey",
    "privatekey", "accesskey", "secretkey", "authorization", "cookie", "cookies",
})
_AUTH_TOKEN_PREFIXES = frozenset({
    "access", "refresh", "auth", "bearer", "oauth", "csrf", "xsrf", "secret", "private", "api",
})


def _normalize_key_name(key: str) -> str:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key.strip())
    return re.sub(r"[^a-z0-9]+", "_", snake.lower()).strip("_")


def _is_always_safe_telemetry_key(key: object, value: Any = _UNSET) -> bool:
    """DOC-027：session_id 与所有 token 用量/会计/统计字段在诊断与同步模式均免于整键抹除。"""
    if not isinstance(key, str):
        return False
    normalized = _normalize_key_name(key)
    if not normalized:
        return False
    compact = normalized.replace("_", "")
    if compact in _STRICT_ONLY_SECRET_KEYS or normalized in _STRICT_ONLY_SECRET_KEYS:
        return False
    if normalized in {"session_id", "session_ids"}:
        return True
    if normalized == "token":
        if value is _UNSET:
            return False
        if isinstance(value, (int, float, bool, Mapping, list, tuple)) or value is None:
            return True
        if isinstance(value, str):
            stripped = value.strip()
            return stripped.isdigit() or _is_diagnostic_error_enum("token", stripped)
        return False
    parts = set(normalized.split("_"))
    if normalized == "tokens" or normalized.endswith("_tokens") or normalized.startswith("tokens_") or "tokens" in parts:
        return not bool(parts & {"password", "passwd", "pwd", "passphrase", "secret", "private", "cookie"})
    if "token" in parts and (parts & _TOKEN_TELEMETRY_WORDS):
        if not (parts & _AUTH_TOKEN_PREFIXES and normalized.endswith("_token")):
            return True
    return False


def _is_diagnostic_safe_key(key: object, value: Any = _UNSET) -> bool:
    if _is_always_safe_telemetry_key(key, value=value):
        return True
    if not isinstance(key, str):
        return False
    normalized = _normalize_key_name(key)
    if not normalized:
        return False
    compact = normalized.replace("_", "")
    if compact in _STRICT_ONLY_SECRET_KEYS or normalized in _STRICT_ONLY_SECRET_KEYS:
        return False
    if normalized in _DIAGNOSTIC_SAFE_KEYS:
        return True
    return any(normalized.endswith(suffix) for suffix in _DIAGNOSTIC_META_SUFFIXES)


def _is_sensitive_key(key: object, *, diagnostic_mode: bool = False, value: Any = _UNSET) -> bool:
    if not isinstance(key, str):
        return False
    if _is_always_safe_telemetry_key(key, value=value):
        return False
    if diagnostic_mode and _is_diagnostic_safe_key(key, value=value):
        return False
    normalized = _normalize_key_name(key)
    if not normalized:
        return False
    parts = set(normalized.split("_"))
    if parts & _SENSITIVE_KEY_WORDS:
        return True
    compact = normalized.replace("_", "")
    if compact in _SENSITIVE_KEY_WORDS:
        return True
    if any(compact.endswith(suffix) for suffix in _SENSITIVE_KEY_SUFFIXES):
        return True
    return bool(parts & _SENSITIVE_KEY_QUALIFIERS) and bool(
        parts & _SENSITIVE_KEY_TOKENS
    )


def _redact_structured_value(
    value: Any, *, mask_source: bool, categories: set[str], counts: list[int],
    depth: int = 0, ancestors: frozenset[int] = frozenset(),
    diagnostic_mode: bool = False, source_policy: str | None = None,
    preserve_diagnostics: bool = False, redact_paths: bool = True,
) -> Any:
    """DOC-009 D4 / DOC-026 唯一递归脱敏规则源（redact 两入口共用）。

    敏感键下的值无论类型（字典、列表、数字、布尔、null）整体替换为固定
    占位符，父键敏感性贯穿容器；诊断模式下对 `session_id` / `*_tokens` /
    状态元数据键免于整值抹除并照常递归清洗其中字符串；容器递归携带祖先链与
    深度/节点预算，循环引用与超深结构一律就地截断。
    counts = [脱敏字段数, 已访问容器节点数]。
    """
    if isinstance(value, (Mapping, list, tuple)):
        if id(value) in ancestors:
            categories.add("cycle_truncated")
            counts[0] += 1
            return _CYCLE_TRUNCATION_MARKER
        if depth >= _MAX_REDACT_DEPTH or counts[1] >= _MAX_REDACT_NODES:
            categories.add("depth_truncated")
            counts[0] += 1
            return _DEPTH_TRUNCATION_MARKER
        counts[1] += 1
        path = ancestors | {id(value)}
        if isinstance(value, Mapping):
            cleaned: dict[Any, Any] = {}
            for key, item in value.items():
                if _is_sensitive_key(key, diagnostic_mode=diagnostic_mode, value=item):
                    categories.add("sensitive_key")
                    counts[0] += 1
                    cleaned[key] = _SENSITIVE_KEY_MARKER
                else:
                    cleaned[key] = _redact_structured_value(
                        item, mask_source=mask_source, categories=categories,
                        counts=counts, depth=depth + 1, ancestors=path,
                        diagnostic_mode=diagnostic_mode, source_policy=source_policy,
                        preserve_diagnostics=preserve_diagnostics,
                        redact_paths=redact_paths,
                    )
            return cleaned
        return [
            _redact_structured_value(
                item, mask_source=mask_source, categories=categories,
                counts=counts, depth=depth + 1, ancestors=path,
                diagnostic_mode=diagnostic_mode, source_policy=source_policy,
                preserve_diagnostics=preserve_diagnostics,
                redact_paths=redact_paths,
            )
            for item in value
        ]
    if isinstance(value, str):
        redacted = redact_sensitive_text(
            value,
            mask_source=mask_source,
            source_policy=source_policy,
            preserve_diagnostics=preserve_diagnostics,
            redact_paths=redact_paths,
        )
        if redacted.categories:
            categories.update(redacted.categories)
            counts[0] += 1
        return str(redacted)
    return value


def redact_diagnostics_payload(
    data: Any,
    mask_source: bool = False,
    *,
    diagnostic_mode: bool = True,
    source_policy: str | None = None,
    preserve_diagnostics: bool = True,
    redact_paths: bool = True,
) -> tuple[Any, list[str]]:
    """递归遍历并深度脱敏任意嵌套字典、列表或字符串结构（DOC-009 D4 / DOC-026 / DOC-027）。"""
    categories: set[str] = set()
    counts = [0, 0]
    processed = _redact_structured_value(
        data,
        mask_source=mask_source,
        categories=categories,
        counts=counts,
        diagnostic_mode=diagnostic_mode,
        source_policy=source_policy,
        preserve_diagnostics=preserve_diagnostics,
        redact_paths=redact_paths,
    )
    return processed, sorted(categories)


def redact_records_for_sync(records: Mapping[str, list]) -> tuple[dict[str, list], list[str], int]:
    """字段级确定性 redact（DOC-211 §4 / DOC-009 D4）：无跨字段计数器，同输入恒同输出，
    保证 manifest_hash 稳定、operation_id 不漂移。返回 (records, categories, 字段数)。"""
    categories: set[str] = set()
    counts = [0, 0]
    redacted = {
        kind: [
            _redact_structured_value(
                item, mask_source=False, categories=categories, counts=counts,
                diagnostic_mode=False, source_policy="none", preserve_diagnostics=True,
            )
            for item in items
        ]
        for kind, items in records.items()
    }
    return redacted, sorted(categories), counts[0]


def iter_record_strings(value: Any) -> "Iterator[str]":
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(item, str):
                yield f"{key}: {item}"
            else:
                yield from iter_record_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from iter_record_strings(item)


def raise_secret_shape(where: str, matched: str, *, policy: str) -> None:
    if policy == "redact":
        raise SensitiveSyncError(
            f"{where} redact 脱敏后仍命中凭据形状({matched[:12]!r}…)，拒绝上传{_REDACT_UNUSABLE_HINT}")
    raise SensitiveSyncError(
        f"{where} 命中疑似凭据或密钥形状({matched[:12]!r}…)，拒绝上传{_SENSITIVE_EXIT_HINTS}")


def validate_secret_shapes(records: Mapping[str, list], *, policy: str = "block") -> None:
    """构建闸同源复扫（DOC-211 §4）：三类正则之外的真凭据形状（sk-/JWT/DSN 等）。

    push 主路径在构建闸（enforce_credential_block）已扫过，此处对 import/upload
    直连路径补强（审计实证旧 3 正则弱闸放行 bare sk-/JWT/DSN/键位 AKIA）。
    """
    if policy == "allow":
        return
    from core.governance.secret_redactor import find_unredacted_secrets
    for kind, items in records.items():
        for index, record in enumerate(items or []):
            if not isinstance(record, dict):
                continue
            for text in iter_record_strings(record):
                matches = find_unredacted_secrets(text)
                if matches:
                    raise_secret_shape(f"{kind}[{index}]", matches[0], policy=policy)


def emit_policy_audit(policy: str, categories: list[str], redacted_count: int) -> None:
    """DOC-211 G3：非 block 档必须留痕（用户级审计文件，只增不阻，绝不含原值）。"""
    try:
        base = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx")))
        audit_path = base / "logs" / "sync-policy-audit.jsonl"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        reject_symlink_components(audit_path)
        entry = {
            "ts": _datetime.datetime.now(_datetime.timezone.utc).isoformat(timespec="seconds"),
            "policy": policy,
            "categories": categories,
            "redacted_fields": redacted_count,
            "pid": os.getpid(),
        }
        with open(audit_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception:  # noqa: BLE001 - 审计失败绝不阻断同步主流程
        pass


def prepare_records_for_sync(records: Mapping[str, list], *,
                             policy: str = "redact") -> dict[str, Any]:
    """DOC-211：push/upload 发网前的敏感策略统一入口（默认档安全默认 redact，F-025）。

    必须在 manifest_hash/envelope 构建之前调用（redact 会改内容，幂等键在
    manifest 之后派生会错位）。block=三正则+凭据形状双扫描，命中即拒（原语义
    + import 弱闸补强）；redact=span 整段占位符替换后双重复扫，仍命中即拒；
    allow=原样放行（留审计事件）。
    """
    if policy not in SENSITIVE_POLICIES:
        raise SensitiveSyncError(f"未知敏感策略: {policy!r}（允许 {'/'.join(SENSITIVE_POLICIES)}）")
    if policy == "allow":
        emit_policy_audit("allow", [], 0)
        return {"records": records, "policy": policy,
                "categories": [], "redacted_count": 0}
    if policy == "redact":
        redacted, categories, count = redact_records_for_sync(records)
        validate_records_for_sync(redacted, policy="redact")
        validate_secret_shapes(redacted, policy="redact")
        emit_policy_audit("redact", categories, count)
        return {"records": redacted, "policy": policy,
                "categories": categories, "redacted_count": count}
    validate_records_for_sync(records, policy="block")
    validate_secret_shapes(records, policy="block")
    return {"records": records, "policy": policy,
            "categories": [], "redacted_count": 0}


def wire_project_id(project_id: str) -> int | None:
    if not project_id:
        return None
    value = str(project_id)
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError("project_id 必须是服务端返回的正整数 ID")
    return int(value)


def validate_pull_envelope(data: object, *, scope: str, project_id: str = "") -> None:
    """严格校验 V2 pull 响应（DOC-008 §5.2）；缺失 schema 或 legacy 字段一律拒绝。"""
    validate_pull_response(data, scope=scope, project_id=project_id)



# Compatibility aliases
_scan_wire_value = scan_wire_value
_raise_sensitive_hit = raise_sensitive_hit
_scan_kind = scan_kind
_iter_record_strings = iter_record_strings
_raise_secret_shape = raise_secret_shape
_validate_secret_shapes = validate_secret_shapes
_emit_policy_audit = emit_policy_audit
_wire_project_id = wire_project_id
