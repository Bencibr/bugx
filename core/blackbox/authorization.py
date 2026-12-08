#!/usr/bin/env python3
"""红队授权与作用域：显式授权、环境变量凭据、逐目标方法白名单、预算与限速。

本模块只负责“允许打哪里、以谁的身份、打多少”，不负责载荷与裁决。任何
缺失、过期、越界或凭据引用失败都必须 fail-closed，不得静默降级。
"""

from __future__ import annotations

import calendar
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from core.blackbox.contracts import (
    MAX_REDTEAM_REQUESTS,
    BlackboxBlocked,
    BlackboxError,
    validate_redteam_authorization,
)
from core.blackbox.redact import REDACTED, redact_headers, redact_text

_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_FORBIDDEN_HEADERS = frozenset({
    "host", "content-length", "transfer-encoding", "connection",
    "accept-encoding", "proxy-connection", "upgrade", "te", "trailer",
})
_SECRET_HEADER = re.compile(
    r"(?i)(?:authorization|cookie|token|secret|api[_-]?key|session|credential|auth)"
)
_MAX_HEADER_VALUE = 4096
_MAX_AUTHORIZATION_LIFETIME = 7 * 24 * 60 * 60
_CLOCK_SKEW_SECONDS = 300
_MIN_SCRUB_LENGTH = 8


def _parse_utc(text: str) -> float:
    return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))


def origin_key(url: str) -> tuple[str, str, int]:
    """返回可比较的 (scheme, host, port)；URL 必须是无凭据的 HTTP(S)。"""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("not an absolute HTTP(S) URL")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("URL must not embed credentials")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except (ValueError, TypeError) as exc:
        raise BlackboxError(f"invalid target URL: {url}") from exc
    return parsed.scheme.lower(), parsed.hostname.lower(), int(port)


@dataclass(frozen=True)
class ScopeTarget:
    origin: tuple[str, str, int]
    methods: frozenset[str]
    path_prefixes: tuple[str, ...]

    def matches(self, method: str, url: str) -> bool:
        if method not in self.methods:
            return False
        if origin_key(url) != self.origin:
            return False
        path = urlsplit(url).path or "/"
        for prefix in self.path_prefixes:
            base = prefix.rstrip("/")
            if path == prefix or path == base or path.startswith(base + "/"):
                return True
        return False


@dataclass(frozen=True)
class Identity:
    name: str
    headers: Mapping[str, str]


@dataclass(frozen=True)
class CallbackConfig:
    mode: str
    base_url: str | None
    hits_path: Path | None


class SecretScrubber:
    """把运行时凭据值从任何落盘文本中精确擦除，再叠加通用令牌脱敏。"""

    def __init__(self, secrets: Iterable[str]):
        values = {str(item) for item in secrets if item and len(str(item)) >= _MIN_SCRUB_LENGTH}
        self._values = sorted(values, key=len, reverse=True)

    def text(self, value: str | None) -> str:
        result = redact_text("" if value is None else str(value))
        for secret in self._values:
            result = result.replace(secret, REDACTED)
        return result

    def headers(self, headers: Mapping[str, Any] | None) -> dict[str, str]:
        result = redact_headers(headers)
        return {name: self.text(value) for name, value in result.items()}


class RateLimiter:
    def __init__(self, requests_per_second: float):
        self._interval = 1.0 / float(requests_per_second)
        self._last: float | None = None

    def wait(self, deadline: float) -> None:
        now = time.monotonic()
        if self._last is not None:
            target = self._last + self._interval
            if target > deadline:
                raise BlackboxBlocked("rate limiter would exceed the execution deadline")
            delay = target - now
            if delay > 0:
                time.sleep(delay)
        self._last = time.monotonic()


class RequestBudget:
    def __init__(self, limit: int):
        self.limit = min(int(limit), MAX_REDTEAM_REQUESTS)
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def consume(self) -> None:
        if self.used >= self.limit:
            raise BlackboxBlocked(f"redteam request budget exhausted ({self.limit})")
        self.used += 1


def _resolve_headers(env_name: str, environ: Mapping[str, str]) -> dict[str, str]:
    raw = environ.get(env_name)
    if not raw:
        raise BlackboxBlocked(f"identity env var is missing: {env_name}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BlackboxBlocked(f"identity env var is not valid JSON: {env_name}") from exc
    if not isinstance(payload, dict) or not payload:
        raise BlackboxBlocked(f"identity env var must be a non-empty JSON object: {env_name}")
    headers: dict[str, str] = {}
    for name, value in payload.items():
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            raise BlackboxBlocked(f"identity env var contains an invalid header name: {env_name}")
        if name.lower() in _FORBIDDEN_HEADERS:
            raise BlackboxBlocked(f"identity env var must not set transport header {name!r}")
        if not isinstance(value, str) or "\r" in value or "\n" in value or "\x00" in value:
            raise BlackboxBlocked(f"identity env var contains an invalid header value: {name}")
        if len(value) > _MAX_HEADER_VALUE:
            raise BlackboxBlocked(f"identity header value is too long: {name}")
        headers[name] = value
    return headers


class Authorization:
    """已解析、已校验、可执行的授权上下文。"""

    def __init__(
        self,
        document: Mapping[str, Any],
        *,
        project_root: str | Path,
        environ: Mapping[str, str] | None = None,
        now: float | None = None,
    ):
        item = validate_redteam_authorization(dict(document))
        self.document = item
        self.authorization_sha256 = _sha_payload(item)
        self.project_root = Path(project_root).expanduser().resolve()
        env = os.environ if environ is None else environ
        current = time.time() if now is None else float(now)
        self.issued_at = _parse_utc(item["issued_at"])
        self.expires_at = _parse_utc(item["expires_at"])
        if not item["acknowledged"]:
            raise BlackboxBlocked("redteam authorization is not acknowledged")
        if self.issued_at > current + _CLOCK_SKEW_SECONDS:
            raise BlackboxBlocked("redteam authorization is issued in the future")
        if self.expires_at <= current:
            raise BlackboxBlocked("redteam authorization has expired")
        if self.expires_at - self.issued_at > _MAX_AUTHORIZATION_LIFETIME:
            raise BlackboxBlocked("redteam authorization lifetime exceeds 7 days")

        self.targets = tuple(
            ScopeTarget(
                origin=origin_key(target["origin"]),
                methods=frozenset(target["methods"]),
                path_prefixes=tuple(target["path_prefixes"]),
            )
            for target in item["targets"]
        )
        self.allowed_checks = frozenset(item["allowed_checks"])
        self.max_requests = int(item["max_requests"])
        self.rate_per_second = float(item["rate_per_second"])

        identities: dict[str, Identity] = {}
        secrets: list[str] = []
        for identity in item["identities"]:
            if identity["name"] == "anon":
                headers: dict[str, str] = {}
            else:
                headers = _resolve_headers(identity["headers_env"], env)
                for name, value in headers.items():
                    if _SECRET_HEADER.search(name):
                        secrets.append(value)
            identities[identity["name"]] = Identity(
                name=identity["name"], headers=dict(headers),
            )
        self.identities = identities
        self.scrubber = SecretScrubber(secrets)

        callback = item["callback"]
        if callback["mode"] == "local":
            self.callback = CallbackConfig(mode="local", base_url=None, hits_path=None)
        else:
            hits = Path(str(callback["hits_path"])).expanduser()
            resolved = (hits if hits.is_absolute() else self.project_root / hits).resolve()
            if resolved != self.project_root and self.project_root not in resolved.parents:
                raise BlackboxBlocked("callback hits_path escapes the project root")
            self.callback = CallbackConfig(
                mode="url", base_url=str(callback["base_url"]), hits_path=resolved,
            )

    @classmethod
    def load(
        cls,
        path: str | Path,
        *,
        project_root: str | Path,
        environ: Mapping[str, str] | None = None,
        now: float | None = None,
    ) -> "Authorization":
        target = Path(path).expanduser().resolve()
        if not target.is_file():
            raise BlackboxError(f"redteam authorization file not found: {target}")
        try:
            if target.stat().st_size > 1024 * 1024:
                raise BlackboxError(f"redteam authorization file is too large: {target}")
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BlackboxError(f"redteam authorization is not valid JSON: {target}") from exc
        return cls(payload, project_root=project_root, environ=environ, now=now)

    def identity(self, name: str) -> Identity:
        try:
            return self.identities[name]
        except KeyError as exc:
            raise BlackboxError(f"unknown identity: {name}") from exc

    def resolve_target(self, url: str) -> ScopeTarget:
        for target in self.targets:
            if target.origin == origin_key(url):
                return target
        raise BlackboxBlocked(f"target origin is outside the authorization scope: {url}")

    def require_scope(self, method: str, url: str) -> None:
        target = self.resolve_target(url)
        if not target.matches(method, url):
            raise BlackboxBlocked(
                f"request is outside the authorization scope: {method} {url}"
            )


def _sha_payload(payload: Mapping[str, Any]) -> str:
    from core.blackbox.contracts import sha256_payload

    return sha256_payload(dict(payload))
