#!/usr/bin/env python3
"""有界同源探索：生成可审计的探索计划（导航-only）。

红线：
- 只做 GET 导航与链接发现，不点击按钮、不填表、不提交任何变更；
- 同源 + 页面数 + 深度 + 截止时间四重硬边界；
- 401/403 视为不可达而不是通过；零页面即 BLOCKED。
"""

from __future__ import annotations

import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

from core.blackbox.browser import settle_page
from core.blackbox.contracts import (
    MAX_DEADLINE_SECONDS,
    MAX_DEPTH,
    MAX_PAGES,
    BlackboxBlocked,
    BlackboxError,
    SCHEMA_PLAN,
    sha256_bytes,
    stable_id,
    utc_now,
    validate_plan,
)
from core.blackbox.fsutil import write_json

ASSET_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".css", ".js",
    ".mjs", ".map", ".woff", ".woff2", ".ttf", ".eot", ".pdf", ".zip", ".gz",
    ".mp4", ".webm", ".mp3", ".wav", ".avif",
})
SKIP_PREFIXES = ("mailto:", "javascript:", "tel:", "data:", "blob:", "about:")


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise BlackboxError(f"invalid target URL: {url}")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def normalize_url(url: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    netloc = host if port in (None, 80 if scheme == "http" else 443) else f"{host}:{port}"
    path = parsed.path or "/"
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


def _crawlable(url: str, origin: tuple[str, str, int]) -> bool:
    if url.startswith(SKIP_PREFIXES):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if (parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)) != origin:
        return False
    if Path(parsed.path).suffix.lower() in ASSET_EXTENSIONS:
        return False
    return True


def explore(
    target_url: str,
    *,
    out_dir: str | Path,
    max_pages: int = MAX_PAGES,
    max_depth: int = MAX_DEPTH,
    deadline_s: float = 45.0,
    screenshot: bool = True,
    observe_s: float = 0.8,
) -> dict[str, Any]:
    """从 target_url 出发做有界同源 BFS，返回并落盘探索计划。

    `observe_s` 是每页的最小观测窗口：`networkidle` 可能早于纯计时器
    渲染，留一个短窗口避免把晚渲染页面截成空壳。
    """
    if not 1 <= max_pages <= MAX_PAGES:
        raise BlackboxError(f"max_pages must be within 1..{MAX_PAGES}")
    if not 0 <= max_depth <= MAX_DEPTH:
        raise BlackboxError(f"max_depth must be within 0..{MAX_DEPTH}")
    if not 1 <= deadline_s <= MAX_DEADLINE_SECONDS:
        raise BlackboxError(f"deadline_s must be within 1..{MAX_DEADLINE_SECONDS}")
    if not 0 <= observe_s <= 5:
        raise BlackboxError("observe_s must be within 0..5")

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise BlackboxBlocked("Playwright is not available; run `bugx probe ui --check`") from exc

    origin = _origin(target_url)
    directory = Path(out_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    start_url = normalize_url(target_url)
    queue: deque[tuple[str, int]] = deque([(start_url, 0)])
    visited: set[str] = {start_url}
    recorded: set[str] = set()
    pages: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    assertions: list[dict[str, Any]] = []
    started = time.monotonic()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(ignore_https_errors=False)
        page = context.new_page()
        try:
            while queue and len(pages) < max_pages:
                remaining = deadline_s - (time.monotonic() - started)
                if remaining < 1.0:
                    break
                url, depth = queue.popleft()
                timeout_ms = int(min(10.0, remaining) * 1000)
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                except PlaywrightError as exc:
                    if not pages:
                        raise BlackboxBlocked(f"exploration could not load the target: {exc}") from exc
                    continue
                page_started = time.monotonic()
                status = response.status if response is not None else 0
                if status in (401, 403):
                    if not pages:
                        raise BlackboxBlocked(f"exploration is blocked by HTTP {status}: {url}")
                    continue
                settle_page(page, deadline_s - (time.monotonic() - started))
                observe_remaining = min(
                    observe_s - (time.monotonic() - page_started),
                    deadline_s - (time.monotonic() - started) - 0.25,
                )
                if observe_remaining > 0:
                    try:
                        page.wait_for_timeout(int(observe_remaining * 1000))
                    except PlaywrightError:
                        pass
                if page.url.startswith(SKIP_PREFIXES) or not _crawlable(page.url, origin):
                    if not pages:
                        raise BlackboxBlocked(f"target redirected outside the configured origin: {page.url}")
                    continue
                final_url = normalize_url(page.url)
                if final_url in recorded:
                    continue
                recorded.add(final_url)
                visited.add(final_url)
                title = (page.title() or "").strip()[:256] or final_url
                index = len(pages) + 1
                shot_sha = None
                if screenshot:
                    shot_path = directory / f"page-{index:03d}.png"
                    try:
                        data = page.screenshot(path=str(shot_path), full_page=False)
                        shot_sha = sha256_bytes(data)
                    except PlaywrightError:
                        shot_sha = None
                dom_sha = sha256_bytes(page.content().encode("utf-8"))
                page_record = {
                    "url": final_url, "title": title, "depth": depth, "dom_sha256": dom_sha,
                }
                if shot_sha:
                    page_record["screenshot_sha256"] = shot_sha
                pages.append(page_record)
                steps.append({
                    "id": f"step-{index:04d}", "action": "goto", "url": final_url, "depth": depth,
                })
                assertions.append({
                    "id": f"assert-{index:04d}", "kind": "page_loaded",
                    "path": final_url, "expected": title,
                })
                if depth < max_depth:
                    raw_links = page.eval_on_selector_all(
                        "a[href]", "els => els.map(e => e.getAttribute('href')).filter(Boolean)",
                    )
                    for href in raw_links[:200]:
                        candidate = normalize_url(urljoin(final_url, str(href)))
                        if candidate in visited or not _crawlable(candidate, origin):
                            continue
                        visited.add(candidate)
                        queue.append((candidate, depth + 1))
        finally:
            context.close()
            browser.close()

    if not pages:
        raise BlackboxBlocked("exploration produced no observable pages")

    origin_host = origin[1] if origin[2] in (80, 443) else f"{origin[1]}:{origin[2]}"
    plan = {
        "schema_version": SCHEMA_PLAN,
        "plan_id": stable_id("P", {"target": start_url, "pages": pages}),
        "target": {"url": start_url, "origin": f"{origin[0]}://{origin_host}"},
        "bounds": {"max_pages": max_pages, "max_depth": max_depth, "deadline_s": deadline_s},
        "pages": pages,
        "steps": steps,
        "assertions": assertions,
        "provenance": {
            "capability": "explore",
            "created_by": "bugx.blackbox.plan",
            "created_at": utc_now(),
        },
    }
    validate_plan(plan)
    write_json(directory, "plan.json", plan)
    return plan
