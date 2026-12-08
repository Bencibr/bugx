"""Runtime breakpoint and bounded same-origin route discovery."""

from __future__ import annotations

import posixpath
import re
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

BREAKPOINTS = r"""
() => {
  const widths = new Set();
  let partial = false;
  const rootSize = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  const walk = (rules) => {
    for (const rule of rules) {
      const media = rule.media;
      if (media && typeof media.mediaText === 'string') {
        const pattern = /\((min|max)-width\s*:\s*([\d.]+)(px|em|rem)\)/gi;
        let match;
        while ((match = pattern.exec(media.mediaText)) !== null) {
          const size = Number(match[2]) * (match[3].toLowerCase() === 'px' ? 1 : rootSize);
          widths.add(Math.round(size));
        }
      }
      if (rule.cssRules) {
        try { walk(rule.cssRules); } catch (error) { partial = true; }
      }
    }
  };
  for (const sheet of document.styleSheets) {
    try { walk(sheet.cssRules); } catch (error) { partial = true; }
  }
  return {widths: Array.from(widths).sort((a, b) => a - b), partial};
}
"""

DENY = re.compile(r"logout|signout|delete|remove|destroy|pay|checkout|confirm|order", re.I)


def discover_breakpoints(page: Any) -> dict:
    """Read width media queries from the stylesheets the page actually loaded."""
    try:
        result = page.evaluate(BREAKPOINTS)
    except Exception as exc:
        return {"widths": [], "partial": True, "reason": str(exc).splitlines()[0][:200]}
    widths = [int(value) for value in result.get("widths", [])
              if isinstance(value, int) and 240 <= value <= 2560]
    return {"widths": sorted(set(widths))[:12], "partial": bool(result.get("partial")),
            "source": "runtime-style-sheets"}


def derive_viewports(defaults: tuple[tuple[str, int, int], ...], discovered: dict,
                     limit: int = 8) -> tuple[tuple[tuple[str, int, int], ...], dict]:
    """Add boundary viewports for discovered widths without exceeding the audit limit."""
    viewports = list(defaults)
    names = {name for name, _, _ in viewports}
    widths = {width for _, width, _ in viewports}
    added: list[dict] = []
    for width in discovered.get("widths", []):
        for candidate in (width - 1, width):
            if len(viewports) >= limit:
                break
            if candidate in widths or not 240 <= candidate <= 2560:
                continue
            name = f"bp-{candidate}"
            if name in names:
                continue
            viewports.append((name, candidate, 900))
            names.add(name)
            widths.add(candidate)
            added.append({"name": name, "width": candidate, "breakpoint": width})
    meta = {**discovered, "viewports": [name for name, _, _ in viewports], "added": added}
    return tuple(viewports), meta


def _origin(url: str) -> tuple[str, str, int] | None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def _path_prefix(url: str) -> str:
    path = urlsplit(url).path or "/"
    if path.endswith("/"):
        return path
    base = posixpath.dirname(path) or "/"
    return "/" if base == "/" else base.rstrip("/") + "/"


def _clean(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))


def discover_routes(page: Any, start_url: str, max_pages: int = 5) -> list[str]:
    """Return the start URL plus bounded same-origin, same-prefix UI routes."""
    origin = _origin(start_url)
    if origin is None:
        return [start_url]
    prefix = _path_prefix(start_url)
    candidates: list[str] = []

    def accept(url: str) -> bool:
        if _origin(url) != origin:
            return False
        parsed = urlsplit(url)
        if not parsed.path.startswith(prefix) or DENY.search(parsed.path + "?" + parsed.query):
            return False
        return parsed.scheme in {"http", "https"}

    try:
        response = page.request.get(urljoin(start_url, "/sitemap.xml"), timeout=5000)
        body = response.text() if response.ok else ""
    except Exception:
        body = ""
    if body and "<loc>" in body:
        for match in re.finditer(r"<loc>\s*(.*?)\s*</loc>", body, re.S):
            url = _clean(match.group(1).replace("&amp;", "&"))
            if accept(url):
                candidates.append(url)
    if not candidates:
        try:
            links = page.eval_on_selector_all(
                "a[href]", "els => els.map((el) => el.href)")
        except Exception:
            links = []
        for url in links:
            if isinstance(url, str):
                cleaned = _clean(url)
                if accept(cleaned):
                    candidates.append(cleaned)
    result = [_clean(start_url)]
    for url in candidates:
        if url not in result:
            result.append(url)
        if len(result) >= max_pages:
            break
    return result[:max_pages]
