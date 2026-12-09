"""Bounded static design-system metrics for a project's CSS sources."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.infra.fs_walk import walk_filtered

MAX_FILES = 200
MAX_BYTES = 2 * 1024 * 1024
SKIP_DIRS = {
    ".git", ".bugx", ".opencode", ".codex", ".claude", ".pi", "node_modules",
    ".venv", "venv", "env", "__pycache__", "dist", "build", ".next", ".nuxt", "coverage",
}
COMMENT = re.compile(r"/\*.*?\*/", re.S)
DECLARATION = re.compile(r"(?m)([-a-zA-Z]+)\s*:\s*([^;{}]+)")
COLOR = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)|hsla?\([^)]*\)")
MEDIA = re.compile(r"\((?:min|max)-width\s*:\s*([\d.]+)(px|em|rem)\)", re.I)
LOGICAL = re.compile(r"^(?:margin|padding)-(?:left|right)$|^text-align$|^(?:left|right)$")


def _files(root: Path) -> tuple[list[Path], bool]:
    found: list[Path] = []
    truncated = False
    for path in walk_filtered(
        root,
        extensions=frozenset({".css"}),
        skip_dirs=SKIP_DIRS,
        follow_symlinks=False,
        max_files=MAX_FILES + 1,
    ):
        if len(found) >= MAX_FILES:
            truncated = True
            break
        try:
            if path.stat().st_size > MAX_BYTES:
                truncated = True
                continue
        except OSError:
            truncated = True
            continue
        found.append(path)
    return found, truncated


def audit_static_design(root: Path, contract: Any) -> dict:
    """Report palette, type scale, !important and logical-property drift."""
    root = Path(root).resolve()
    budgets = dict(contract.check("static"))
    files, truncated = _files(root)
    colors: set[str] = set()
    fonts: set[str] = set()
    media: set[int] = set()
    important = 0
    hardcoded = 0
    tokenized = 0
    logical: list[dict] = []
    declarations = 0
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            truncated = True
            continue
        text = COMMENT.sub("", text)
        relative = str(path.relative_to(root))
        for match in DECLARATION.finditer(text):
            prop, value = match.group(1).lower(), match.group(2).strip()
            if not value:
                continue
            declarations += 1
            important += value.count("!important")
            if prop == "font-size":
                fonts.add(re.sub(r"\s+", " ", value).lower())
            if prop == "text-align" and value.lower() in {"left", "right"}:
                if len(logical) < 20:
                    logical.append({"path": relative, "property": prop, "value": value.lower()})
            elif LOGICAL.fullmatch(prop) and len(logical) < 20:
                logical.append({"path": relative, "property": prop, "value": value})
            found = COLOR.findall(value)
            if found:
                colors.update(item.lower() for item in found)
                if "var(" in value:
                    tokenized += len(found)
                else:
                    hardcoded += len(found)
        for match in MEDIA.finditer(text):
            value = float(match.group(1))
            unit = match.group(2).lower()
            width = round(value * 16) if unit in {"em", "rem"} else round(value)
            if 240 <= width <= 2560:
                media.add(width)
    metrics = {
        "colors": len(colors),
        "font_sizes": len(fonts),
        "important": important,
        "hardcoded_colors": hardcoded,
        "tokenized_colors": tokenized,
        "logical_properties": len(logical),
        "breakpoints": sorted(media),
        "declarations": declarations,
    }
    exceeded = [
        name for name, limit in (("colors", budgets["max_colors"]),
                                 ("font_sizes", budgets["max_font_sizes"]),
                                 ("important", budgets["max_important"]))
        if metrics[name] > limit
    ]
    if not files:
        status = "UNVERIFIED"
    elif exceeded:
        status = "FAIL" if budgets.get("enforce") else "UNVERIFIED"
    else:
        status = "PASS"
    return {
        "status": status,
        "files_scanned": len(files),
        "truncated": truncated,
        "budgets": budgets,
        "metrics": metrics,
        "exceeded": exceeded,
        "samples": {
            "colors": sorted(colors)[:12],
            "font_sizes": sorted(fonts)[:12],
            "logical_properties": logical,
        },
        **({"reason": "no CSS sources found"} if not files else {}),
        **({"reason": f"design budgets exceeded: {', '.join(exceeded)}"} if exceeded else {}),
    }
