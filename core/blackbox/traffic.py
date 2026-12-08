#!/usr/bin/env python3
"""HTTP 流量录制与确定性回放（不依赖 eBPF，macOS/Linux 同构）。

录制：Playwright 页面加载期的请求/响应；落盘前完成 header/body/URL 脱敏。
回放：默认仅 GET/HEAD；写方法必须显式 `--allow-mutating`。带脱敏凭据的
请求回放后若得到 401/403，按 `BLOCKED` 处理，绝不当成缺陷。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from core.blackbox.browser import settle_page
from core.blackbox.contracts import (
    MAX_BODY_BYTES,
    MAX_TRAFFIC_RECORDS,
    SCHEMA_TRAFFIC,
    SCHEMA_TRAFFIC_REPORT,
    BlackboxBlocked,
    BlackboxError,
    sha256_text,
    stable_id,
    utc_now,
    validate_traffic,
    validate_traffic_report,
)
from core.blackbox.fsutil import read_json, write_json
from core.blackbox.redact import redact_body, redact_headers, redact_url

VOLATILE_KEY = re.compile(
    r"(?i)(?:timestamp|time|date|nonce|csrf|xsrf|request[_-]?id|trace[_-]?id|expires|token|session)"
)
VOLATILE_PATTERNS = (
    re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b"),
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
)
SKIP_HEADERS = frozenset({
    "host", "content-length", "connection", "transfer-encoding", "keep-alive",
    "proxy-connection", "upgrade", "te", "trailer", "accept-encoding",
})
SKIP_RESOURCE_TYPES = frozenset({"websocket", "media", "eventsource"})


def _normalize(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return "<deep>"
    if isinstance(value, dict):
        return {
            key: ("<volatile>" if VOLATILE_KEY.search(str(key)) else _normalize(item, depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalize(item, depth + 1) for item in value[:200]]
    if isinstance(value, str):
        result = value
        for pattern in VOLATILE_PATTERNS:
            result = pattern.sub("<volatile>", result)
        return result
    return value


def _normalized_digest(body: bytes | str | None) -> tuple[str, int]:
    raw = b"" if body is None else (body if isinstance(body, bytes) else body.encode("utf-8", "replace"))
    text = raw[:MAX_BODY_BYTES].decode("utf-8", "replace")
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            text = json.dumps(_normalize(parsed), ensure_ascii=False, sort_keys=True)
        except json.JSONDecodeError:
            pass
    return sha256_text(text), len(raw)


CAPTURE_OBSERVE_S = 2.0
MAX_OBSERVE_S = 5.0


def capture(
    target_url: str,
    *,
    out_dir: str | Path,
    max_records: int = MAX_TRAFFIC_RECORDS,
    deadline_s: float = 45.0,
    observe_s: float = CAPTURE_OBSERVE_S,
) -> dict[str, Any]:
    """录制页面加载期 HTTP 流量并落盘脱敏后的 `bugx.traffic.v1`。

    `observe_s` 是页面加载后的最小观测窗口：`networkidle` 可能早于定时器
    触发的 XHR，纯靠网络空闲会漏录晚发请求。
    """
    if not 1 <= max_records <= MAX_TRAFFIC_RECORDS:
        raise BlackboxError(f"max_records must be within 1..{MAX_TRAFFIC_RECORDS}")
    if not 0.5 <= observe_s <= MAX_OBSERVE_S:
        raise BlackboxError(f"observe_s must be within 0.5..{MAX_OBSERVE_S}")
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise BlackboxBlocked("Playwright is not available; run `bugx probe ui --check`") from exc

    directory = Path(out_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    started = time.monotonic()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(ignore_https_errors=False)
        page = context.new_page()

        def on_response(response: Any) -> None:
            if len(records) >= max_records or time.monotonic() - started > deadline_s:
                return
            request = response.request
            if request.resource_type in SKIP_RESOURCE_TYPES:
                return
            try:
                request_body = request.post_data_buffer
            except (PlaywrightError, AttributeError):
                request_body = None
            try:
                response_body = response.body()
            except (PlaywrightError, AttributeError):
                response_body = None
            request_digest, _ = _normalized_digest(request_body)
            response_digest, _ = _normalized_digest(response_body)
            _, request_preview = redact_body(request_body)
            _, response_preview = redact_body(response_body)
            records.append({
                "seq": len(records),
                "method": request.method,
                "url": redact_url(request.url),
                "resource_type": request.resource_type,
                "request_headers": redact_headers(request.headers),
                "request_body_sha256": request_digest,
                "request_body_preview": request_preview,
                "status": response.status,
                "response_headers": redact_headers(response.headers),
                "response_body_sha256": response_digest,
                "response_body_preview": response_preview,
                "duration_ms": 0.0,
            })

        page.on("response", on_response)
        try:
            page.goto(target_url, wait_until="load", timeout=int(min(20.0, deadline_s) * 1000))
            settle_page(page, deadline_s - (time.monotonic() - started))
            elapsed_ms = (time.monotonic() - started) * 1000
            remaining_ms = min(observe_s * 1000 - elapsed_ms, deadline_s * 1000 - elapsed_ms - 250)
            if remaining_ms > 0:
                page.wait_for_timeout(int(remaining_ms))
        except PlaywrightError as exc:
            if not records:
                raise BlackboxBlocked(f"traffic capture failed: {exc}") from exc
        finally:
            context.close()
            browser.close()

    document = {
        "schema_version": SCHEMA_TRAFFIC,
        "session_id": stable_id("T", {"target": target_url, "records": records}),
        "target": target_url,
        "captured_at": utc_now(),
        "records": records,
    }
    validate_traffic(document)
    write_json(directory, "traffic.json", document)
    return document


def _replay_headers(headers: dict[str, str]) -> dict[str, str]:
    result = {}
    for name, value in headers.items():
        if name.lower() in SKIP_HEADERS or value == "<redacted>":
            continue
        result[name] = value
    return result


def _request(url: str, method: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes] | None:
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(MAX_BODY_BYTES)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def replay(
    traffic_path: str | Path,
    *,
    out_dir: str | Path,
    repeat: int = 2,
    allow_mutating: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """回放录制流量并与基线比较；返回 `bugx.traffic-report.v1`。"""
    if not 1 <= repeat <= 5:
        raise BlackboxError("repeat must be within 1..5")
    document = validate_traffic(read_json(Path(traffic_path).expanduser().resolve()))
    directory = Path(out_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    origin = urlsplit(document["target"])
    base_origin = f"{origin.scheme}://{origin.netloc}"

    cases: list[dict[str, Any]] = []
    passed = failed = blocked = 0
    for record in document["records"]:
        method = str(record["method"]).upper()
        if method not in {"GET", "HEAD"} and not allow_mutating:
            continue
        if not record["url"].startswith(base_origin):
            continue
        runs = []
        for _ in range(repeat):
            result = _request(record["url"], method, _replay_headers(record["request_headers"]), timeout)
            runs.append(result)
        if any(run is None for run in runs):
            blocked += 1
            cases.append({
                "seq": record["seq"], "method": method, "url": record["url"],
                "status": {"expected": record["status"] or 0, "actual": 0, "pass": False},
                "body": {"expected": record["response_body_sha256"], "actual": "0" * 64, "pass": False},
                "divergence": ["network_error"], "stable": False,
            })
            continue
        statuses = {run[0] for run in runs}
        bodies = {_normalized_digest(run[1])[0] for run in runs}
        stable = len(statuses) == 1 and len(bodies) == 1
        actual_status = runs[0][0]
        actual_body = _normalized_digest(runs[0][1])[0]
        divergence = []
        if actual_status in (401, 403) and (record["status"] or 0) < 400:
            divergence.append("auth_blocked")
            blocked += 1
        else:
            if actual_status != record["status"]:
                divergence.append("status_mismatch")
            if actual_body != record["response_body_sha256"]:
                divergence.append("body_mismatch")
        if not stable:
            divergence.append("unstable")
        ok = not divergence
        if ok:
            passed += 1
        elif "auth_blocked" not in divergence:
            failed += 1
        cases.append({
            "seq": record["seq"],
            "method": method,
            "url": record["url"],
            "status": {"expected": record["status"] or 0, "actual": actual_status, "pass": actual_status == record["status"]},
            "body": {"expected": record["response_body_sha256"], "actual": actual_body, "pass": actual_body == record["response_body_sha256"]},
            "divergence": divergence,
            "stable": stable,
        })

    if not cases:
        status = "BLOCKED"
    elif failed:
        status = "FAIL"
    elif blocked:
        status = "BLOCKED"
    elif all(case["stable"] for case in cases):
        status = "PASS"
    else:
        status = "UNVERIFIED"

    report = {
        "schema_version": SCHEMA_TRAFFIC_REPORT,
        "report_id": stable_id("TR", {"session": document["session_id"], "cases": cases}),
        "baseline_session": document["session_id"],
        "target": document["target"],
        "oracle": {"tier": "invariant", "provenance": "runtime-invariant"},
        "replay": {
            "repeat": repeat,
            "records_total": len(document["records"]),
            "records_replayed": len(cases),
        },
        "cases": cases,
        "summary": {
            "passed": passed, "failed": failed, "blocked": blocked, "status": status,
        },
    }
    validate_traffic_report(report)
    write_json(directory, "traffic-report.json", report)
    return report
