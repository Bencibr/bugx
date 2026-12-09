#!/usr/bin/env python3
"""Cross-platform bounded filesystem traversal, path normalization, and Python/UTF-8 helpers."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".bugx",
    ".opencode",
    ".codex",
    ".claude",
    ".cline",
    ".vscode",
    ".agents",
    ".cursor",
    ".gemini",
    ".idea",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    "dist",
    "build",
    "out",
    "target",
    "vendor",
    "Pods",
    "DerivedData",
    ".next",
    ".nuxt",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    "coverage",
    ".tools",
})

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def is_symlink_or_reparse(path: Path) -> bool:
    """Return True if *path* is a symbolic link or Windows NTFS reparse point."""
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            st = path.lstat()
            if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
                return True
    except OSError:
        return True
    return False


def walk_filtered(
    root: str | os.PathLike[str],
    *,
    extensions: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    names: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    skip_dirs: frozenset[str] | set[str] | None = DEFAULT_SKIP_DIRS,
    skip_hidden_dirs: bool = False,
    follow_symlinks: bool = False,
    max_files: int | None = None,
    sort_entries: bool = True,
    dir_predicate: Callable[[Path, str], bool] | None = None,
    file_predicate: Callable[[Path], bool] | None = None,
    on_error: Callable[[OSError], None] | None = None,
) -> Iterator[Path]:
    """Yield regular files under *root* with early in-place directory pruning.

    Unlike ``Path.rglob("*")``, this helper prunes excluded directories
    (such as ``node_modules``, ``.git``, ``target``, ``dist``, ``build``,
    ``.bugx``) directly inside ``dirnames[:]`` before descending and skips
    symbolic links/Windows reparse points when ``follow_symlinks=False``.
    """
    base_root = Path(root)
    if not base_root.is_dir():
        return
    if not follow_symlinks and is_symlink_or_reparse(base_root):
        return

    norm_exts = {ext.lower() for ext in extensions} if extensions is not None else None
    norm_names = set(names) if names is not None else None
    skip_set = skip_dirs or frozenset()
    emitted = 0

    for dirpath, dirnames, filenames in os.walk(
        base_root,
        topdown=True,
        followlinks=follow_symlinks,
        onerror=on_error,
    ):
        dir_path = Path(dirpath)
        kept_dirs: list[str] = []
        for name in dirnames:
            if name in skip_set:
                continue
            if skip_hidden_dirs and name.startswith("."):
                continue
            candidate_dir = dir_path / name
            if not follow_symlinks and is_symlink_or_reparse(candidate_dir):
                continue
            if dir_predicate is not None and not dir_predicate(candidate_dir, name):
                continue
            kept_dirs.append(name)
        if sort_entries:
            kept_dirs.sort()
        dirnames[:] = kept_dirs

        iter_files = sorted(filenames) if sort_entries else filenames
        for name in iter_files:
            if max_files is not None and emitted >= max_files:
                return
            candidate = dir_path / name
            if not follow_symlinks and is_symlink_or_reparse(candidate):
                continue
            if norm_exts is not None or norm_names is not None:
                ext_match = norm_exts is not None and candidate.suffix.lower() in norm_exts
                name_match = norm_names is not None and name in norm_names
                if not (ext_match or name_match):
                    continue
            if not candidate.is_file():
                continue
            if file_predicate is not None and not file_predicate(candidate):
                continue
            emitted += 1
            yield candidate


def count_filtered_files(
    root: str | os.PathLike[str],
    *,
    extensions: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    skip_dirs: frozenset[str] | set[str] | None = DEFAULT_SKIP_DIRS,
    max_count: int | None = None,
) -> tuple[int, bool]:
    """Count matching files with early pruning; returns ``(count, truncated)``."""
    count = 0
    cap = (max_count + 1) if max_count is not None and max_count > 0 else None
    for _path in walk_filtered(
        root,
        extensions=extensions,
        skip_dirs=skip_dirs,
        sort_entries=False,
        max_files=cap,
    ):
        count += 1
        if max_count is not None and max_count > 0 and count > max_count:
            return max_count, True
    return count, False


def normalize_path_key(path: str | os.PathLike[str]) -> str:
    """Return a platform-normalized path identity key safe for Windows case/8.3 paths."""
    raw = os.fspath(path)
    if not raw:
        return ""
    try:
        resolved = os.path.realpath(raw)
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(resolved)


def same_normalized_path(
    left: str | os.PathLike[str] | None,
    right: str | os.PathLike[str] | None,
) -> bool:
    """Compare two filesystem paths using OS-native case and separator rules."""
    if not left or not right:
        return False
    return normalize_path_key(left) == normalize_path_key(right)


def default_python_executable() -> str:
    """Return the active Python interpreter path without assuming a ``python3`` alias."""
    if sys.executable:
        return sys.executable
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            return found
    return "python"


def text_subprocess_kwargs(
    *, encoding: str = "utf-8", errors: str = "replace",
) -> dict[str, Any]:
    """Return standard UTF-8 text kwargs for ``subprocess.run`` / ``Popen``."""
    return {
        "text": True,
        "encoding": encoding,
        "errors": errors,
    }


def reconfigure_stdio_utf8() -> None:
    """Ensure stdout/stderr use UTF-8 with replacement on Windows codepage consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError, RuntimeError):
                pass


__all__ = [
    "DEFAULT_SKIP_DIRS",
    "count_filtered_files",
    "default_python_executable",
    "is_symlink_or_reparse",
    "normalize_path_key",
    "reconfigure_stdio_utf8",
    "same_normalized_path",
    "text_subprocess_kwargs",
    "walk_filtered",
]
