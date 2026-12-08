#!/usr/bin/env python3
"""浏览器观测辅助：有界等待异步渲染稳定。

先等 `networkidle`；超时后回退到 DOM 稳定性探测（连续 DOM_STABLE_MS 不变），
用于长轮询/心跳页面。只做 best-effort：仍不稳定就返回 timeout，调用方继续
取证，不得把超时伪装成失败或通过。Playwright 延迟导入，保证 CLI 在未安装
浏览器依赖时仍能加载本模块。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

SETTLE_TIMEOUT_MS = 2000
NETWORK_BUDGET_MS = 1200
DOM_POLL_MS = 100
DOM_STABLE_MS = 300
MIN_REMAINING_MS = 750


def settle_page(page: Any, remaining_s: float) -> tuple[bool, float, str]:
    """等待渲染稳定；返回 (settled, settle_ms, strategy)。

    strategy 取值：networkidle / dom-stable / timeout / skipped / unavailable。
    """
    remaining_ms = int(remaining_s * 1000)
    if remaining_ms <= MIN_REMAINING_MS:
        return False, 0.0, "skipped"
    try:
        from playwright.sync_api import Error as PlaywrightError
    except ImportError:  # pragma: no cover - 调用方已确保 Playwright 可用
        return False, 0.0, "unavailable"

    started = time.monotonic()
    total_budget = min(SETTLE_TIMEOUT_MS, remaining_ms - 250)
    network_budget = min(NETWORK_BUDGET_MS, total_budget)
    try:
        page.wait_for_load_state("networkidle", timeout=network_budget)
        return True, round((time.monotonic() - started) * 1000, 2), "networkidle"
    except PlaywrightError:
        pass

    deadline = started + total_budget / 1000
    previous: str | None = None
    stable_since: float | None = None
    while time.monotonic() < deadline:
        try:
            digest = hashlib.sha256(page.content().encode("utf-8")).hexdigest()
        except PlaywrightError:
            break
        now = time.monotonic()
        if digest == previous:
            if stable_since is None:
                stable_since = now
            elif (now - stable_since) * 1000 >= DOM_STABLE_MS:
                return True, round((now - started) * 1000, 2), "dom-stable"
        else:
            previous = digest
            stable_since = None
        try:
            page.wait_for_timeout(DOM_POLL_MS)
        except PlaywrightError:
            break
    return False, round((time.monotonic() - started) * 1000, 2), "timeout"


def ready_state(page: Any) -> str | None:
    """读取 document.readyState；不可读时返回 None（仅观测，不参与判定）。"""
    try:
        return str(page.evaluate("document.readyState"))
    except Exception:  # 页面关闭或执行上下文销毁
        return None
