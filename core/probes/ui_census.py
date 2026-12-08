"""Rendered style census for the Web UI audit.

The browser-side pass enforces a closed world: every visible element inside the
declared scope may only use the allowed font, color and spacing values. It is
opt-in through ``checks.census`` in DESIGN.md and never mutates the page.
"""

from __future__ import annotations

MEASURE_CENSUS = r"""
(census) => {
  const nodeLimit = 4000;
  const groupLimit = 60;
  const unknownLimit = 12;
  const root = document.documentElement;
  const rootStyle = getComputedStyle(root);
  const rootFont = parseFloat(rootStyle.fontSize) || 16;
  const rect = (node) => node.getBoundingClientRect();
  const cache = new WeakMap();
  const style = (node) => {
    let value = cache.get(node);
    if (!value) {
      value = getComputedStyle(node);
      cache.set(node, value);
    }
    return value;
  };
  const visible = (node) => {
    const box = rect(node);
    return box.width > 0 && box.height > 0 && node.checkVisibility({
      checkOpacity: true, checkVisibilityCSS: true,
    });
  };
  const locator = (node) => {
    const parts = [];
    for (let el = node; el && el !== root; el = el.parentElement) {
      if (el.id) {
        const id = '#' + CSS.escape(el.id);
        if (document.querySelectorAll(id).length === 1) {
          parts.unshift(id);
          break;
        }
      }
      let position = 1;
      for (let sib = el.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.localName === el.localName) position++;
      }
      parts.unshift(CSS.escape(el.localName) + ':nth-of-type(' + position + ')');
    }
    return parts.join(' > ') || 'html';
  };
  const result = {
    status: 'UNVERIFIED', scope: census.scope || 'body', scanned: 0,
    truncated: false, failure_count: 0, failures: [], unknown_count: 0, unknown: [],
    samples: {text: 0, color: 0, spacing: 0},
  };
  const groups = new Map();
  const failure = (property, actual, node) => {
    result.failure_count++;
    const value = String(actual).slice(0, 160);
    const key = property + '\u0000' + value;
    let row = groups.get(key);
    if (!row) {
      if (groups.size >= groupLimit) return;
      row = {property, actual: value, count: 0, selectors: []};
      groups.set(key, row);
      result.failures.push(row);
    }
    row.count++;
    if (row.selectors.length < 3) {
      const selector = locator(node).slice(0, 200);
      if (!row.selectors.includes(selector)) row.selectors.push(selector);
    }
  };
  const unknown = (reason, node) => {
    result.unknown_count++;
    if (result.unknown.length < unknownLimit) {
      result.unknown.push({reason, selector: node ? locator(node).slice(0, 200) : null});
    }
  };
  const unresolved = (reason) => unknown(reason, null);
  const finish = () => {
    const sections = [
      ['text', census.text], ['color', census.color], ['spacing', census.spacing],
    ];
    for (const [name, rules] of sections) {
      if (rules && result.samples[name] === 0) unknown('no-' + name + '-samples', null);
    }
    result.status = result.failure_count ? 'FAIL'
      : (result.unknown_count || result.truncated || result.scanned === 0) ? 'UNVERIFIED' : 'PASS';
    return result;
  };
  const resolve = (value) => value.startsWith('--') ?
    rootStyle.getPropertyValue(value).trim() : value;
  const families = (value) => value.replace(/['"]/g, '').toLowerCase()
    .split(',').map((part) => part.trim()).filter(Boolean).join(',');
  const weight = (value) => ({normal: '400', bold: '700'})[value] || value;
  const length = (value) => {
    const match = /^(-?(?:\d+(?:\.\d+)?|\.\d+))(px|rem)?$/.exec(String(value).trim());
    if (!match) return null;
    return Number(match[1]) * (match[2] === 'rem' ? rootFont : 1);
  };
  const canvas = document.createElement('canvas').getContext('2d');
  const rgba = (value) => {
    if (!value || !CSS.supports('color', value) || /currentcolor|var\(/i.test(value)) return null;
    canvas.fillStyle = '#010203';
    canvas.fillStyle = value;
    const first = canvas.fillStyle;
    if (first === '#010203') {
      canvas.fillStyle = '#040506';
      canvas.fillStyle = value;
      if (canvas.fillStyle === '#040506') return null;
    }
    const normalized = canvas.fillStyle;
    if (/^#[0-9a-f]{6}$/i.test(normalized)) {
      return [1, 3, 5].map((start) => parseInt(normalized.slice(start, start + 2), 16)).concat(1);
    }
    const match = /^rgba?\(\s*(\d+(?:\.\d+)?),\s*(\d+(?:\.\d+)?),\s*(\d+(?:\.\d+)?)(?:,\s*(\d*(?:\.\d+)?))?\)$/.exec(normalized);
    return match ? [Number(match[1]), Number(match[2]), Number(match[3]),
                    Number(match[4] ?? 1)] : null;
  };
  const same = (left, right) => left && right &&
    left.every((value, index) => Math.abs(value - right[index]) < 0.001);

  const textRules = {};
  for (const [property, values] of Object.entries(census.text || {})) {
    const allowed = [];
    let resolved = true;
    for (const raw of values) {
      const value = resolve(raw);
      if (!value) { resolved = false; continue; }
      if (property === 'font-family') allowed.push(families(value));
      else if (property === 'font-weight') allowed.push(weight(value));
      else if (property === 'line-height' && value === 'normal') allowed.push('normal');
      else {
        const number = length(value);
        if (number === null) { resolved = false; continue; }
        allowed.push(number);
      }
    }
    if (resolved && allowed.length) textRules[property] = allowed;
    else unresolved('unresolved-text-allowed-value');
  }

  let colorAllowed = null;
  const colorProps = census.color ? census.color.properties : [];
  if (census.color) {
    const allowed = [];
    let resolved = true;
    for (const raw of census.color.allow) {
      const value = resolve(raw);
      const parsed = value ? rgba(value) : null;
      if (!parsed) { resolved = false; continue; }
      allowed.push(parsed);
    }
    if (resolved && allowed.length) colorAllowed = allowed;
    else unresolved('unresolved-color-allowed-value');
  }

  let spacingRule = null;
  const spacingProps = census.spacing ? census.spacing.properties : [];
  if (census.spacing) {
    const scale = [];
    let resolved = true;
    for (const raw of census.spacing.scale) {
      const value = resolve(raw);
      const number = value ? length(value) : null;
      if (number === null) { resolved = false; continue; }
      scale.push(number);
    }
    if (resolved && scale.length) {
      spacingRule = {
        scale, tolerance: census.spacing.tolerance_px ?? 0.5,
        allowZero: census.spacing.allow_zero !== false,
      };
    } else {
      unresolved('unresolved-spacing-allowed-value');
    }
  }

  let roots;
  try {
    const matches = document.querySelectorAll(census.scope || 'body');
    roots = Array.from(matches).slice(0, 4);
  } catch (error) {
    unresolved('invalid-scope-selector');
    return finish();
  }
  if (!roots.length) {
    unresolved('scope-not-found');
    return finish();
  }
  const excludes = census.exclude || [];
  for (const selector of excludes) {
    try {
      document.querySelector(selector);
    } catch (error) {
      unresolved('invalid-exclude-selector');
      return finish();
    }
  }
  const excluded = (node) => excludes.some((selector) => node.closest(selector));

  const animating = new Set();
  for (const animation of document.getAnimations()) {
    const target = animation.effect && animation.effect.target;
    if (target && animation.playState === 'running') animating.add(target);
  }

  const seen = new Set();
  const nodes = [];
  let truncated = false;
  for (const base of roots) {
    if (excluded(base)) continue;
    const add = (node) => {
      if (seen.has(node)) return;
      seen.add(node);
      if (nodes.length >= nodeLimit) {
        truncated = true;
        return;
      }
      nodes.push(node);
    };
    add(base);
    for (const node of base.querySelectorAll('*')) {
      if (truncated) break;
      if (!excluded(node)) add(node);
    }
    if (truncated) break;
  }
  result.truncated = truncated;
  if (nodes.some((node) => node.shadowRoot)) unknown('shadow-dom', null);

  const embedded = 'script,style,noscript,template,option,svg,iframe,canvas';
  const checked = nodes.filter((node) => !node.closest(embedded) && visible(node));
  result.scanned = checked.length;

  const hasText = (node) => Array.from(node.childNodes).some(
    (child) => child.nodeType === 3 && (child.textContent || '').trim());
  const marginProps = ['margin-top', 'margin-right', 'margin-bottom', 'margin-left'];
  const shorthandAuto = (value) => {
    const parts = String(value).trim().split(/\s+/).filter(Boolean);
    if (!parts.length || parts.length > 4) return [];
    const top = parts[0];
    const right = parts[1] ?? top;
    const bottom = parts[2] ?? top;
    const left = parts[3] ?? right;
    const values = {top, right, bottom, left};
    return marginProps.filter((property) => values[property.slice(7)] === 'auto');
  };
  const autoSelectors = new Map();
  let crossOriginStyles = false;
  const registerAuto = (selector, declaration) => {
    const add = (property) => {
      if (!autoSelectors.has(property)) autoSelectors.set(property, new Set());
      autoSelectors.get(property).add(selector);
    };
    const shorthand = declaration.getPropertyValue('margin');
    if (shorthand) for (const property of shorthandAuto(shorthand)) add(property);
    for (const property of marginProps) {
      if ((declaration.getPropertyValue(property) || '').trim() === 'auto') add(property);
    }
  };
  const walkRules = (rules) => {
    for (const rule of rules) {
      if (rule.media && rule.conditionText && !window.matchMedia(rule.conditionText).matches) continue;
      if (typeof CSSSupportsRule !== 'undefined' && rule instanceof CSSSupportsRule &&
          rule.conditionText && !CSS.supports(rule.conditionText)) continue;
      if (rule.selectorText && rule.style) registerAuto(rule.selectorText, rule.style);
      if (rule.cssRules) walkRules(rule.cssRules);
    }
  };
  for (const sheet of document.styleSheets) {
    try {
      walkRules(sheet.cssRules);
    } catch (error) {
      crossOriginStyles = true;
    }
  }
  const declaredAuto = (node) => {
    const properties = new Set();
    for (const property of marginProps) {
      if ((node.style.getPropertyValue(property) || '').trim() === 'auto') properties.add(property);
      const selectors = autoSelectors.get(property);
      if (!selectors) continue;
      for (const selector of selectors) {
        try {
          if (node.matches(selector)) {
            properties.add(property);
            break;
          }
        } catch (error) {
          // Project CSS selectors that the browser rejects are ignored here; the
          // contract scope/exclude selectors already fail closed above.
        }
      }
    }
    const inline = node.style.getPropertyValue('margin');
    if (inline) for (const property of shorthandAuto(inline)) properties.add(property);
    return properties;
  };

  const flagged = new Set();
  for (const node of checked) {
    if (animating.has(node)) {
      if (!flagged.has(node)) {
        flagged.add(node);
        unknown('animating', node);
      }
      continue;
    }
    const computed = style(node);
    const isText = hasText(node);
    if (isText) result.samples.text++;

    if (isText) {
      for (const [property, allowed] of Object.entries(textRules)) {
        const actual = computed.getPropertyValue(property).trim();
        if (!actual) {
          unknown('empty-' + property, node);
          continue;
        }
        let matches = false;
        if (property === 'font-family') {
          matches = allowed.includes(families(actual));
        } else if (property === 'font-weight') {
          matches = allowed.includes(weight(actual));
        } else if (property === 'line-height' && actual === 'normal') {
          matches = allowed.includes('normal');
        } else {
          const number = length(actual);
          if (number === null) {
            unknown('non-length-' + property, node);
            continue;
          }
          matches = allowed.some((value) =>
            typeof value === 'number' && Math.abs(value - number) <= 0.02);
        }
        if (!matches) failure(property, actual, node);
      }
    }

    if (colorAllowed) {
      let sampled = false;
      if (colorProps.includes('color') && isText) {
        const actual = computed.webkitTextFillColor || computed.color;
        const parsed = rgba(actual);
        if (!parsed) unknown('color-unresolved', node);
        else if (parsed[3] > 0) {
          sampled = true;
          if (!colorAllowed.some((value) => same(value, parsed)))
            failure('color', actual, node);
        }
      }
      for (const property of colorProps) {
        if (property === 'color') continue;
        if (property === 'background-color') {
          const parsed = rgba(computed.backgroundColor);
          if (!parsed) {
            unknown('background-color-unresolved', node);
            continue;
          }
          if (parsed[3] === 0) continue;
          if (computed.backgroundImage !== 'none') {
            unknown('background-image', node);
            continue;
          }
          sampled = true;
          if (!colorAllowed.some((value) => same(value, parsed)))
            failure(property, computed.backgroundColor, node);
        } else if (property === 'border-top-color') {
          if (parseFloat(computed.borderTopWidth) === 0 || computed.borderTopStyle === 'none')
            continue;
          const parsed = rgba(computed.borderTopColor);
          if (!parsed) {
            unknown('border-top-color-unresolved', node);
            continue;
          }
          if (parsed[3] === 0) continue;
          sampled = true;
          if (!colorAllowed.some((value) => same(value, parsed)))
            failure(property, computed.borderTopColor, node);
        } else if (property === 'outline-color') {
          if (parseFloat(computed.outlineWidth) === 0 || computed.outlineStyle === 'none')
            continue;
          const parsed = rgba(computed.outlineColor);
          if (!parsed) {
            unknown('outline-color-unresolved', node);
            continue;
          }
          if (parsed[3] === 0) continue;
          sampled = true;
          if (!colorAllowed.some((value) => same(value, parsed)))
            failure(property, computed.outlineColor, node);
        }
      }
      if (sampled) result.samples.color++;
    }

    if (spacingRule) {
      let auto = null;
      let sampled = false;
      for (const property of spacingProps) {
        if (property.startsWith('margin-')) {
          auto = auto || declaredAuto(node);
          if (auto.has(property)) continue;
        }
        const actual = computed.getPropertyValue(property).trim();
        if (!actual || actual === 'auto' || actual === 'normal') continue;
        const number = length(actual);
        if (number === null) {
          unknown('non-length-spacing', node);
          continue;
        }
        sampled = true;
        if (number === 0 && spacingRule.allowZero) continue;
        if (!spacingRule.scale.some((value) =>
          Math.abs(value - number) <= spacingRule.tolerance)) {
          if (property.startsWith('margin-') && crossOriginStyles)
            unknown('cross-origin-margin', node);
          else failure(property, actual, node);
        }
      }
      if (sampled) result.samples.spacing++;
    }
  }
  return finish();
}
"""
