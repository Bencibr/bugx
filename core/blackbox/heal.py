#!/usr/bin/env python3
"""定位器自愈：只允许使用用例显式声明的备选选择器做确定性回退。

不猜测、不改断言、不把失败"治"成通过。每次回退都以收据记录
original → resolved，供证据链复核。
"""

from __future__ import annotations

from typing import Any, Iterable


def resolve_locator(page: Any, selector: str, fallbacks: Iterable[str] | None, *, timeout_ms: int = 2000) -> tuple[Any | None, dict[str, Any] | None]:
    """按原选择器与显式备选顺序解析；返回 (locator, heal_receipt)。"""
    candidates = [selector, *list(fallbacks or [])]
    for index, candidate in enumerate(candidates):
        locator = page.locator(candidate).first
        try:
            locator.wait_for(state="attached", timeout=timeout_ms)
        except Exception:
            continue
        if index == 0:
            return locator, None
        return locator, {
            "original": selector,
            "resolved": candidate,
            "fallback_index": index,
            "strategy": "declared-fallback",
        }
    return None, None
