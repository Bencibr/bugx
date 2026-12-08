#!/usr/bin/env python3
"""`bugx.case.v1` UI 用例执行器。

复用 `WebDynamicProbe.capture_browser_page` 的证据采集能力，不重复实现
截图/DOM/控制台观测。执行结果、自愈收据与截图/DOM 全部落在调用方指定的
受限目录内。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from core.blackbox.browser import ready_state, settle_page
from core.blackbox.contracts import BlackboxBlocked, BlackboxError, validate_case
from core.blackbox.fsutil import sha256_file, write_json, write_text
from core.blackbox.heal import resolve_locator
from core.blackbox.session import append as append_session

SCREENSHOT_NAME = "screenshot.png"
DOM_NAME = "dom.html"


def _assertion(page: Any, assertion: dict[str, Any]) -> tuple[bool, str | None, dict[str, Any] | None]:
    kind = assertion["kind"]
    selector = assertion.get("selector")
    fallbacks = assertion.get("fallbacks") or []
    if kind == "url_contains":
        return assertion["expected"] in page.url, f"url={page.url[:200]}", None
    if kind == "title_contains":
        title = page.title()
        return assertion["expected"] in title, f"title={title[:200]}", None
    if kind == "visible":
        locator, receipt = resolve_locator(page, selector, fallbacks)
        return (locator is not None and locator.is_visible()), "visible" if locator is not None else "missing", receipt
    if kind == "hidden":
        locator = page.locator(selector).first
        try:
            return (locator.count() == 0 or not locator.is_visible()), "hidden", None
        except Exception:
            return True, "hidden", None
    if kind in {"text_contains", "text_equals"}:
        locator, receipt = resolve_locator(page, selector, fallbacks)
        if locator is None:
            return False, "missing", None
        text = (locator.inner_text() or "").strip()
        if kind == "text_contains":
            return assertion["expected"] in text, text[:200], receipt
        return assertion["expected"].strip() == text, text[:200], receipt
    if kind == "attribute_equals":
        locator, receipt = resolve_locator(page, selector, fallbacks)
        if locator is None:
            return False, "missing", None
        actual = locator.get_attribute(assertion["attribute"])
        return actual == assertion["value"], f"{assertion['attribute']}={actual}", receipt
    if kind == "count_at_least":
        locator, receipt = resolve_locator(page, selector, fallbacks)
        try:
            count = page.locator(selector).count()
        except Exception:
            count = 0
        return count >= assertion["count"], f"count={count}", receipt
    raise BlackboxError(f"unsupported assertion kind: {kind}")


def _observe(page: Any) -> dict[str, Any] | None:
    url = page.url
    if not url.startswith(("http://", "https://")):
        return None
    return {"url": url, "dom_sha256": _sha_text(page.content())}


def run_case(
    case: dict[str, Any],
    *,
    out_dir: str | Path,
    timeout_ms: int = 10000,
    journal: bool = True,
) -> dict[str, Any]:
    """执行一条 UI 用例并落盘证据。"""
    case = validate_case(case)
    if "url" not in case["target"]:
        raise BlackboxError("only URL-target cases are executable by the UI runner")
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise BlackboxBlocked("Playwright is not available; run `bugx probe ui --check`") from exc

    directory = Path(out_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    deadline = float(case["bounds"]["deadline_s"])
    step_receipts: list[dict[str, Any]] = []
    assertion_receipts: list[dict[str, Any]] = []
    heal_receipts: list[dict[str, Any]] = []
    console_messages: list[dict[str, Any]] = []
    page_errors: list[str] = []
    blocked_reason: str | None = None

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(ignore_https_errors=False)
        page = context.new_page()
        page.on("console", lambda msg: console_messages.append({
            "type": msg.type, "text": msg.text[:500],
        }))
        page.on("pageerror", lambda exc: page_errors.append(str(exc)[:500]))
        try:
            for step in case["steps"]:
                remaining_ms = int((deadline - (time.monotonic() - started)) * 1000)
                if remaining_ms <= 250:
                    blocked_reason = "case deadline exceeded"
                    break
                action = step["action"]
                selector = step.get("selector")
                try:
                    if action == "goto":
                        page.goto(step["url"], wait_until="domcontentloaded", timeout=min(timeout_ms, remaining_ms))
                    elif action == "wait":
                        page.wait_for_timeout(int(step.get("timeout_s", 1) * 1000))
                    elif action == "press" and not selector:
                        page.keyboard.press(step["key"])
                    elif action == "screenshot":
                        page.screenshot(path=str(directory / f"{step['value']}.png"), full_page=False)
                    else:
                        locator, receipt = resolve_locator(page, selector, step.get("fallbacks"))
                        if receipt:
                            heal_receipts.append({"step": step["id"], **receipt})
                        if locator is None:
                            step_receipts.append({
                                "id": step["id"], "action": action, "status": "FAIL",
                                "reason": f"selector not found: {selector}",
                            })
                            blocked_reason = f"step {step['id']} selector not found"
                            break
                        if action == "click":
                            locator.click(timeout=min(timeout_ms, remaining_ms))
                        elif action == "fill":
                            locator.fill(step.get("value", ""), timeout=min(timeout_ms, remaining_ms))
                        elif action == "press":
                            locator.press(step["key"], timeout=min(timeout_ms, remaining_ms))
                        elif action == "select_option":
                            locator.select_option(step["value"], timeout=min(timeout_ms, remaining_ms))
                        elif action == "hover":
                            locator.hover(timeout=min(timeout_ms, remaining_ms))
                        elif action == "wait_for":
                            locator.wait_for(state=step.get("state", "visible"),
                                             timeout=min(timeout_ms, remaining_ms))
                        else:
                            raise BlackboxError(f"unsupported action: {action}")
                    step_receipts.append({"id": step["id"], "action": action, "status": "ok"})
                    if journal:
                        observation = _observe(page)
                        if observation is not None:
                            append_session(
                                directory,
                                step={"action": action, **({"selector": selector} if selector else {})},
                                observation=observation,
                                status="ok",
                            )
                except PlaywrightTimeoutError as exc:
                    step_receipts.append({
                        "id": step["id"], "action": action, "status": "BLOCKED",
                        "reason": str(exc).splitlines()[0][:300],
                    })
                    blocked_reason = f"step {step['id']} timed out"
                    if journal:
                        observation = _observe(page)
                        if observation is not None:
                            append_session(
                                directory,
                                step={"action": action, **({"selector": selector} if selector else {})},
                                observation=observation,
                                status="blocked",
                            )
                    break
                except (PlaywrightError, ValueError) as exc:
                    step_receipts.append({
                        "id": step["id"], "action": action, "status": "FAIL",
                        "reason": str(exc).splitlines()[0][:300],
                    })
                    blocked_reason = f"step {step['id']} failed"
                    break

            if blocked_reason is None:
                for assertion in case["assertions"]:
                    passed, observed, receipt = _assertion(page, assertion)
                    if receipt:
                        heal_receipts.append({"assertion": assertion["id"], **receipt})
                    assertion_receipts.append({
                        "id": assertion["id"], "kind": assertion["kind"],
                        "status": "PASS" if passed else "FAIL", "observed": observed,
                    })

            settled, settle_ms, settle_strategy = (False, 0.0, "skipped")
            if blocked_reason is None:
                settled, settle_ms, settle_strategy = settle_page(
                    page, deadline - (time.monotonic() - started)
                )

            screenshot_path = directory / SCREENSHOT_NAME
            try:
                page.screenshot(path=str(screenshot_path), full_page=False)
                screenshot_sha = sha256_file(screenshot_path)
            except PlaywrightError:
                screenshot_sha = None
                screenshot_path = None
            dom = page.content()
            dom_path = write_text(directory, DOM_NAME, dom)
            evidence = {
                "url": page.url,
                "title": page.title(),
                "dom_sha256": _sha_text(dom),
                "dom_path": DOM_NAME,
                "screenshot_sha256": screenshot_sha,
                "screenshot_path": SCREENSHOT_NAME if screenshot_sha else None,
                "console": console_messages[:50],
                "page_errors": page_errors[:50],
                "settled": settled,
                "settle_ms": settle_ms,
                "settle_strategy": settle_strategy,
                "ready_state": ready_state(page),
            }
        finally:
            context.close()
            browser.close()

    if blocked_reason is not None:
        status = "BLOCKED"
    elif any(item["status"] == "FAIL" for item in assertion_receipts):
        status = "FAIL"
    else:
        status = "PASS"
    semantic_pending = [item["id"] for item in case.get("semantic", [])]
    report = {
        "schema_version": "bugx.case-run.v1",
        "case_id": case["case_id"],
        "name": case["name"],
        "status": status,
        "reason": blocked_reason,
        "steps": step_receipts,
        "assertions": assertion_receipts,
        "semantic_pending": semantic_pending,
        "heal_receipts": heal_receipts,
        "evidence": evidence,
        "duration_ms": round((time.monotonic() - started) * 1000, 2),
    }
    write_json(directory, "case-run.json", report)
    return report


def _sha_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()
