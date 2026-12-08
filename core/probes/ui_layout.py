"""Isolated WCAG 2.2 layout probes that mutate and restore the audit page."""

from __future__ import annotations

from typing import Any

TEXT_PROBES = r"""
() => {
  const cap = 2000;
  const root = document.documentElement;
  const style = (node) => getComputedStyle(node);
  const visible = (node) => {
    const box = node.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && node.checkVisibility({
      checkOpacity: true, checkVisibilityCSS: true,
    });
  };
  const locator = (node) => {
    const parts = [];
    for (let el = node; el && el !== root; el = el.parentElement) {
      if (el.id) {
        const id = '#' + CSS.escape(el.id);
        if (document.querySelectorAll(id).length === 1) { parts.unshift(id); break; }
      }
      let position = 1;
      for (let sib = el.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.localName === el.localName) position++;
      }
      parts.unshift(CSS.escape(el.localName) + ':nth-of-type(' + position + ')');
    }
    return parts.join(' > ') || 'html';
  };
  const directText = (node) => Array.from(node.childNodes).some(
    (child) => child.nodeType === 3 && (child.textContent || '').trim());
  const overflow = () => Math.max(0, root.scrollWidth - root.clientWidth);
  const clipped = () => {
    const rows = [];
    let seen = 0;
    for (const node of document.body.querySelectorAll('*')) {
      if (seen >= 400) break;
      if (!directText(node) || !visible(node)) continue;
      seen++;
      const s = style(node);
      const clippedX = (s.overflowX === 'hidden' || s.overflowX === 'clip') &&
        node.scrollWidth > node.clientWidth + 1;
      const clippedY = (s.overflowY === 'hidden' || s.overflowY === 'clip') &&
        node.scrollHeight > node.clientHeight + 1;
      if (!clippedX && !clippedY) continue;
      rows.push({
        key: locator(node) + (clippedX ? '|x' : '|y'),
        selector: locator(node), text: (node.textContent || '').trim().slice(0, 60),
        axis: clippedX ? 'x' : 'y',
        scroll: clippedX ? node.scrollWidth : node.scrollHeight,
        client: clippedX ? node.clientWidth : node.clientHeight,
      });
    }
    return rows;
  };
  const baseline = clipped();
  const baselineKeys = new Set(baseline.map((row) => row.key));
  const baselineOverflow = overflow();
  const added = (rows) => rows.filter((row) => !baselineKeys.has(row.key)).slice(0, 20);

  const sheet = document.createElement('style');
  sheet.textContent = '*{line-height:1.5!important;letter-spacing:0.12em!important;' +
    'word-spacing:0.16em!important;}p{margin-bottom:2em!important;}';
  document.head.appendChild(sheet);
  const spacingRows = clipped();
  const spacingOverflow = overflow();
  sheet.remove();
  const spacingNew = added(spacingRows);
  const textSpacing = {
    status: spacingNew.length || spacingOverflow > baselineOverflow + 1 ? 'FAIL' : 'PASS',
    new_clipped: spacingNew, overflow_px: spacingOverflow,
    baseline_overflow_px: baselineOverflow,
  };

  const changed = [];
  let scaled = 0;
  let capped = false;
  for (const node of document.body.querySelectorAll('*')) {
    if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEXTAREA', 'INPUT', 'SELECT', 'OPTION'].includes(node.tagName)) continue;
    if (!directText(node) || !visible(node)) continue;
    if (node.parentElement && directText(node.parentElement)) continue;
    if (scaled >= cap) { capped = true; break; }
    const s = style(node);
    const size = parseFloat(s.fontSize);
    if (!(size > 0) || size > 200) continue;
    changed.push([node, node.style.fontSize, node.style.lineHeight]);
    node.style.fontSize = (size * 2) + 'px';
    const line = parseFloat(s.lineHeight);
    if (line > 0) node.style.lineHeight = (line * 2) + 'px';
    scaled++;
  }
  const resizeRows = clipped();
  const resizeOverflow = overflow();
  for (const [node, fontSize, lineHeight] of changed) {
    node.style.fontSize = fontSize;
    node.style.lineHeight = lineHeight;
  }
  const resizeNew = added(resizeRows);
  const textResize = {
    status: scaled === 0 || capped ? 'UNVERIFIED' :
      (resizeNew.length || resizeOverflow > baselineOverflow + 1 ? 'FAIL' : 'PASS'),
    scaled, capped, new_clipped: resizeNew, overflow_px: resizeOverflow,
    baseline_overflow_px: baselineOverflow,
  };

  const accents = {
    a: 'á', b: 'ƀ', c: 'ç', d: 'ð', e: 'é', f: 'ƒ', g: 'ğ', h: 'ĥ', i: 'í', j: 'ĵ',
    k: 'ķ', l: 'ļ', m: 'ɱ', n: 'ñ', o: 'ó', p: 'þ', q: 'q', r: 'ŕ', s: 'š', t: 'ţ',
    u: 'ú', v: 'ṽ', w: 'ŵ', x: 'ẋ', y: 'ý', z: 'ž', A: 'Á', B: 'Ɓ', C: 'Ç', D: 'Ð',
    E: 'É', F: 'Ƒ', G: 'Ğ', H: 'Ĥ', I: 'Í', J: 'Ĵ', K: 'Ķ', L: 'Ļ', M: 'Ṁ', N: 'Ñ',
    O: 'Ó', P: 'Þ', Q: 'Q', R: 'Ŕ', S: 'Š', T: 'Ţ', U: 'Ú', V: 'Ṽ', W: 'Ŵ', X: 'Ẋ',
    Y: 'Ý', Z: 'Ž',
  };
  const localize = (text) => text
    .replace(/[A-Za-z]/g, (ch) => accents[ch] || ch)
    .replace(/[^\s·]{2,}/g, (word) => word + '·'.repeat(
      Math.max(1, Math.min(12, Math.round(word.length * 0.4)))));
  const originals = [];
  let transformed = 0;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode() && transformed < cap) {
    const node = walker.currentNode;
    const parent = node.parentElement;
    if (!parent || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEXTAREA', 'INPUT', 'SELECT', 'OPTION', 'TITLE']
      .includes(parent.tagName)) continue;
    const value = node.nodeValue || '';
    if (!value.trim() || value.length > 500) continue;
    originals.push([node, value]);
    node.nodeValue = localize(value);
    transformed++;
  }
  const pseudoRows = clipped();
  const pseudoOverflow = overflow();
  for (const [node, value] of originals) node.nodeValue = value;
  const pseudoNew = added(pseudoRows);
  const pseudoLocale = {
    status: transformed === 0 ? 'UNVERIFIED' :
      (pseudoNew.length || pseudoOverflow > baselineOverflow + 1 ? 'FAIL' : 'PASS'),
    transformed, new_clipped: pseudoNew, overflow_px: pseudoOverflow,
    baseline_overflow_px: baselineOverflow,
  };

  return {text_spacing: textSpacing, text_resize: textResize, pseudo_locale: pseudoLocale};
}
"""

REFLOW_PROBE = r"""
(reflow) => {
  const root = document.documentElement;
  const style = (node) => getComputedStyle(node);
  const visible = (node) => {
    const box = node.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && node.checkVisibility({
      checkOpacity: true, checkVisibilityCSS: true,
    });
  };
  const overflow = Math.max(0, root.scrollWidth - root.clientWidth);
  const anchors = reflow.map((rule) => {
    const matches = document.querySelectorAll(rule.selector);
    const node = matches.length === 1 ? matches[0] : null;
    const shown = !!node && visible(node);
    const box = shown ? node.getBoundingClientRect() : null;
    let clipped = false;
    for (let parent = node; box && parent && parent !== document.body; parent = parent.parentElement) {
      const s = style(parent), bounds = parent.getBoundingClientRect();
      const hidden = (value) => value === 'hidden' || value === 'clip';
      clipped ||= hidden(s.overflowX) &&
        (box.left < bounds.left - 1 || box.right > bounds.right + 1 ||
         (parent === node && parent.scrollWidth > parent.clientWidth + 1));
      clipped ||= hidden(s.overflowY) &&
        (box.top < bounds.top - 1 || box.bottom > bounds.bottom + 1 ||
         (parent === node && parent.scrollHeight > parent.clientHeight + 1));
    }
    return {id: rule.id, selector: rule.selector, status: shown && !clipped ? 'PASS' : 'FAIL',
            shown, clipped};
  });
  return {matched: matchMedia('(forced-colors: active)').matches, overflow_px: overflow, anchors};
}
"""

MOTION_PROBE = r"""
() => {
  const matched = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const samples = [];
  let count = 0;
  for (const node of document.querySelectorAll('*')) {
    if (count >= 400) break;
    const box = node.getBoundingClientRect();
    if (box.width <= 0 || box.height <= 0) continue;
    const s = getComputedStyle(node);
    const seconds = (value) => Math.max(...String(value).split(',')
      .map((part) => parseFloat(part) || 0));
    const animation = s.animationName !== 'none' ? seconds(s.animationDuration) : 0;
    const transition = seconds(s.transitionDuration);
    if (Math.max(animation, transition) <= 0.2) continue;
    count++;
    if (samples.length < 10) {
      samples.push({tag: node.localName, id: node.id || null,
        animation_s: animation, transition_s: transition,
        iteration: s.animationIterationCount});
    }
  }
  return {matched, count, samples};
}
"""


def _blocked(reason: str) -> dict[str, str]:
    return {"status": "BLOCKED", "reason": reason.splitlines()[0][:240]}


def _text_probes(page: Any, contract: Any) -> dict[str, dict]:
    enabled = {
        "text_spacing": contract.check("text_spacing"),
        "text_resize": contract.check("text_resize"),
        "pseudo_locale": contract.check("pseudo_locale"),
    }
    if not any(enabled.values()):
        return {}
    try:
        result = page.evaluate(TEXT_PROBES)
    except Exception as exc:
        return {name: _blocked(str(exc)) for name, on in enabled.items() if on}
    return {name: result[name] for name, on in enabled.items() if on and name in result}


def _forced_colors(page: Any, contract: Any) -> dict | None:
    if not contract.check("forced_colors"):
        return None
    try:
        page.emulate_media(forced_colors="active")
        try:
            result = page.evaluate(REFLOW_PROBE, list(contract.reflow))
        finally:
            page.emulate_media(forced_colors="none")
    except Exception as exc:
        return _blocked(str(exc))
    if not result.get("matched"):
        return {"status": "BLOCKED", "reason": "forced-colors emulation did not apply"}
    if not contract.reflow:
        return {**result, "status": "UNVERIFIED",
                "reason": "declare reflow anchors to verify forced-colors rendering"}
    failed = [row for row in result["anchors"] if row["status"] != "PASS"]
    status = "FAIL" if failed or result["overflow_px"] > 1 else "PASS"
    return {**result, "status": status}


def _motion(page: Any, contract: Any) -> dict | None:
    if not contract.check("motion"):
        return None
    try:
        page.emulate_media(reduced_motion="reduce")
        try:
            result = page.evaluate(MOTION_PROBE)
        finally:
            page.emulate_media(reduced_motion="no-preference")
    except Exception as exc:
        return _blocked(str(exc))
    if not result.get("matched"):
        return {"status": "BLOCKED", "reason": "reduced-motion emulation did not apply"}
    return {**result, "status": "PASS" if result["count"] == 0 else "UNVERIFIED"}


def measure_extras(page: Any, contract: Any) -> dict[str, dict]:
    """Run enabled layout probes; each probe restores the page before returning."""
    extras: dict[str, dict] = {}
    extras.update(_text_probes(page, contract))
    forced = _forced_colors(page, contract)
    if forced is not None:
        extras["forced_colors"] = forced
    motion = _motion(page, contract)
    if motion is not None:
        extras["motion"] = motion
    return extras
