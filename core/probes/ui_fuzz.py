"""Seeded, bounded UI monkey testing with observable invariants."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CANDIDATES = r"""
() => {
  const deny = /delete|remove|logout|signout|destroy|pay|checkout|confirm|order/i;
  const out = [];
  let index = 0;
  for (const el of document.querySelectorAll(
      'button,a[href],[role="button"],input,textarea,select')) {
    if (out.length >= 60) break;
    if (el.matches('[type="password"],[type="hidden"],[type="file"],[type="submit"],' +
                   'form,[data-bugx-fuzz-skip]')) continue;
    const box = el.getBoundingClientRect();
    if (box.width <= 0 || box.height <= 0) continue;
    if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
    const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
    if (deny.test(text)) continue;
    const tag = el.localName;
    const kind = tag === 'select' ? 'select' :
      (tag === 'input' || tag === 'textarea') ? 'fill' : 'click';
    el.setAttribute('data-bugx-fuzz-id', String(index));
    out.push({id: index, selector: `[data-bugx-fuzz-id="${index}"]`, kind,
              text: text.slice(0, 60)});
    index++;
  }
  return out;
}
"""

STATE = r"""
() => ({
  overflow: Math.max(0, document.documentElement.scrollWidth - document.documentElement.clientWidth),
  nodes: document.querySelectorAll('*').length,
  url: location.href,
})
"""


def _origin(url: str) -> tuple[str, str, int] | None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def run_ui_fuzz(browser: Any, url: str, *, steps: int, seed: int,
                viewport: dict, directory: Path) -> dict:
    """Run a deterministic monkey session and stop at the first invariant break."""
    from playwright.sync_api import Error, TimeoutError

    if steps <= 0:
        return {"status": "SKIPPED", "seed": seed, "steps": 0}
    origin = _origin(url)
    errors: list[str] = []
    actions: list[dict] = []
    failures: list[dict] = []
    baseline = 0
    context = None
    try:
        context = browser.new_context(viewport=viewport, service_workers="block")
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc).splitlines()[0][:240]))
        page.on("console", lambda msg: errors.append(msg.text.splitlines()[0][:240])
                if msg.type == "error" else None)
        page.on("dialog", lambda dialog: dialog.dismiss())

        def guard(route: Any) -> None:
            request = route.request
            if request.is_navigation_request() and _origin(request.url) != origin:
                route.abort()
            else:
                route.continue_()

        page.route("**/*", guard)
        page.goto(url, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(300)
        baseline_state = page.evaluate(STATE)
        baseline = int(baseline_state["overflow"])
        baseline_errors = len(errors)
        rng = random.Random(seed)
        for index in range(steps):
            candidates = page.evaluate(CANDIDATES)
            action: dict[str, Any]
            if candidates and rng.random() < 0.7:
                choice = rng.choice(candidates)
                action = {"type": choice["kind"], "selector": choice["selector"],
                          "text": choice["text"], "target": choice["id"]}
            else:
                kind = rng.choice(["press", "press", "scroll"])
                action = ({"type": "press", "key": rng.choice(["Tab", "Tab", "Enter", "Escape"])}
                          if kind == "press" else
                          {"type": "scroll", "dy": rng.choice([200, 400, -200])})
            try:
                if action["type"] == "click":
                    page.locator(action["selector"]).click(timeout=1200)
                elif action["type"] == "fill":
                    page.locator(action["selector"]).fill(
                        f"bugx-{rng.randint(0, 9999)}", timeout=1200)
                elif action["type"] == "select":
                    page.locator(action["selector"]).select_option(index=1, timeout=1200)
                elif action["type"] == "press":
                    page.keyboard.press(action["key"])
                else:
                    page.mouse.wheel(0, action["dy"])
                action["performed"] = True
            except (TimeoutError, Error) as exc:
                action["performed"] = False
                action["reason"] = str(exc).splitlines()[0][:160]
            actions.append(action)
            page.wait_for_timeout(120)
            state = page.evaluate(STATE)
            problem = None
            if len(errors) > baseline_errors:
                problem = f"page error: {errors[baseline_errors]}"
            elif int(state["overflow"]) > baseline + 4:
                problem = f"horizontal overflow grew to {state['overflow']}px"
            elif _origin(state["url"]) != origin:
                problem = "navigation left the audited origin"
            elif int(state["nodes"]) > 50000:
                problem = "DOM node budget exceeded"
            if problem:
                failures.append({"step": index + 1, "action": action, "reason": problem})
                record = None
                try:
                    path = directory / f"fuzz-fail-{index + 1}.png"
                    page.screenshot(path=path)
                    import hashlib
                    record = {"path": path.name,
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                except (OSError, Error):
                    record = None
                failures[-1]["screenshot"] = record
                break
        final_state = page.evaluate(STATE)
        status = "FAIL" if failures else ("UNVERIFIED" if not actions else "PASS")
        return {
            "status": status, "seed": seed, "steps": len(actions),
            "baseline_overflow_px": baseline,
            "final_overflow_px": int(final_state["overflow"]),
            "errors": errors[:10], "failures": failures, "actions": actions[:60],
        }
    except (Error, OSError, ValueError) as exc:
        return {"status": "BLOCKED", "seed": seed, "steps": len(actions),
                "reason": str(exc).splitlines()[0][:240], "actions": actions[:60]}
    finally:
        if context is not None:
            context.close()
