#!/usr/bin/env python3
"""OAST 回连证据：本地回环监听 + 用户回调日志导入。

本地模式只绑定 127.0.0.1 的临时端口，token 单次消费、有界记录；用户回调
模式只读取授权声明的 JSONL 命中文件，引擎不会主动访问回调地址。两种模式
都只证明“目标是否回连”，不把无命中解释成安全。
"""

from __future__ import annotations

import calendar
import json
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from core.blackbox.contracts import BlackboxBlocked

TOKEN_PATTERN = "0123456789abcdef"
MAX_LOCAL_HITS = 50
MAX_USER_CALLBACK_LINES = 500
MAX_USER_CALLBACK_BYTES = 1024 * 1024
MAX_HITS_PER_TOKEN = 5


def new_token() -> str:
    return secrets.token_hex(16)


def callback_url(base_url: str, token: str) -> str:
    return f"{base_url.rstrip('/')}/{token}"


@dataclass(frozen=True)
class OastHit:
    token: str
    received_at: str
    method: str
    path: str
    source: str

    def as_dict(self) -> dict[str, str]:
        return {
            "token": self.token,
            "received_at": self.received_at,
            "method": self.method,
            "path": self.path,
            "source": self.source,
        }


class _TokenState:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.hits: list[OastHit] = []
        self.lock = threading.Lock()

    def add(self, hit: OastHit) -> bool:
        with self.lock:
            if len(self.hits) >= MAX_HITS_PER_TOKEN:
                return False
            self.hits.append(hit)
            self.event.set()
            return True


class LocalOastServer:
    """只记录回连的最小 HTTP 监听器；不解析请求体，不执行任何内容。"""

    def __init__(self) -> None:
        self._states: dict[str, _TokenState] = {}
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "bugx-oast"
            sys_version = ""

            def _record(self) -> None:
                parsed = urlsplit(self.path)
                token = parsed.path.strip("/").split("/")[0]
                if not token:
                    query = parse_qs(parsed.query)
                    token = str((query.get("token") or [""])[0])
                if len(token) != 32 or any(ch not in TOKEN_PATTERN for ch in token):
                    self._respond(404)
                    return
                state = owner._state(token)
                hit = OastHit(
                    token=token,
                    received_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    method=self.command,
                    path=parsed.path[:512],
                    source=str(self.client_address[0])[:64],
                )
                state.add(hit)
                self._respond(204)

            def _respond(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                self._record()

            def do_HEAD(self) -> None:  # noqa: N802
                self._record()

            def do_POST(self) -> None:  # noqa: N802
                self._record()

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    def _state(self, token: str) -> _TokenState:
        with self._lock:
            state = self._states.get(token)
            if state is None:
                if len(self._states) >= MAX_LOCAL_HITS:
                    raise BlackboxBlocked("local OAST listener is at capacity")
                state = _TokenState()
                self._states[token] = state
            return state

    def wait_for(self, token: str, wait_s: float, deadline: float) -> list[OastHit]:
        state = self._state(token)
        remaining = min(float(wait_s), max(0.0, deadline - time.monotonic()))
        if remaining > 0:
            state.event.wait(remaining)
        with state.lock:
            return list(state.hits)

    def close(self) -> None:
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()
            self._thread.join(timeout=2.0)


def read_user_callback_hits(
    path: Path,
    token: str,
    *,
    since: float,
) -> list[OastHit]:
    """读取用户 OAST 服务的 JSONL 命中日志；只接受精确 token。"""
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size > MAX_USER_CALLBACK_BYTES:
        raise BlackboxBlocked("user callback hits file exceeds the size limit")
    hits: list[OastHit] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines(MAX_USER_CALLBACK_LINES)
    except OSError:
        return []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("token") != token:
            continue
        received = record.get("received_at") or record.get("at") or record.get("timestamp")
        if isinstance(received, (int, float)):
            when = float(received)
            received_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
        elif isinstance(received, str):
            received_text = received[:64]
            when = _parse_timestamp(received)
        else:
            continue
        if when is not None and when < since - 1:
            continue
        hits.append(OastHit(
            token=token,
            received_at=received_text,
            method=str(record.get("method") or "GET")[:16],
            path=str(record.get("path") or "/")[:512],
            source=str(record.get("source") or "")[:64],
        ))
        if len(hits) >= MAX_HITS_PER_TOKEN:
            break
    return hits


def _parse_timestamp(value: str) -> float | None:
    try:
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))
    except ValueError:
        return None
