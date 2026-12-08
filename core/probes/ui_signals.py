"""Bounded browser UX signals collected from the audited page."""

from __future__ import annotations

from typing import Any

COLLECT = r"""
async () => {
  const result = {cls: 0, lcp_ms: 0, long_tasks: 0, dcl_ms: 0, load_ms: 0};
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) {
        if (!entry.hadRecentInput) result.cls += entry.value;
      }
    }).observe({type: 'layout-shift', buffered: true});
  } catch (error) { /* unsupported */ }
  try {
    new PerformanceObserver((list) => {
      const entries = list.getEntries();
      if (entries.length) {
        result.lcp_ms = Math.round(entries[entries.length - 1].startTime);
      }
    }).observe({type: 'largest-contentful-paint', buffered: true});
  } catch (error) { /* unsupported */ }
  try {
    new PerformanceObserver((list) => {
      result.long_tasks += list.getEntries().length;
    }).observe({type: 'longtask', buffered: true});
  } catch (error) { /* unsupported */ }
  const navigation = performance.getEntriesByType('navigation')[0];
  if (navigation) {
    result.dcl_ms = Math.round(navigation.domContentLoadedEventEnd || 0);
    result.load_ms = Math.round(navigation.loadEventEnd || 0);
  }
  await new Promise((resolve) => setTimeout(resolve, 300));
  result.cls = Math.round(result.cls * 10000) / 10000;
  return result;
}
"""


def collect_signals(page: Any) -> dict:
    """Return CLS/LCP/long-task observability without changing the page."""
    try:
        result = page.evaluate(COLLECT)
    except Exception as exc:
        return {"status": "BLOCKED", "reason": str(exc).splitlines()[0][:200]}
    if not isinstance(result, dict):
        return {"status": "UNVERIFIED", "reason": "signals payload is not an object"}
    return {"status": "PASS", **result}
