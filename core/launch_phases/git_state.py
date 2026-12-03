#!/usr/bin/env python3
"""Read-only Git baseline snapshots for acceptance receipts (DOC-013).

The helpers here never write Git state, never initialize a repository, and
never follow symlinks while hashing dirty files.  They are shared by ``pre``
(start snapshot), ``post`` (end snapshot) and the receipt re-signing index.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

_GIT_TIMEOUT_SECONDS = 10
_MAX_DIRTY_FILES = 200
_MAX_DIGEST_BYTES = 16 * 1024 * 1024


def _run_git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )


def parse_porcelain_paths(raw: bytes) -> list[str] | None:
    """Parse ``git status --porcelain=v1 -z`` output; return None on malformed data."""
    records = raw.split(b"\0")
    paths: set[str] = set()
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 4:
            return None
        status = record[:2]
        paths.add(os.fsdecode(record[3:]))
        if b"R" in status or b"C" in status:
            if index >= len(records) or not records[index]:
                return None
            paths.add(os.fsdecode(records[index]))
            index += 1
    return sorted(paths)


def split_runtime_state_paths(
    root: Path, paths: list[str] | None,
) -> tuple[list[str], list[str]]:
    """Split dirty paths into source paths and ``.bugx`` runtime-state paths."""
    if not paths:
        return [], []
    try:
        import core.bugx_paths as bugx_paths

        runtime_root = Path(bugx_paths.bugx_root(Path(root).resolve())).resolve()
    except Exception:
        runtime_root = (Path(root).resolve() / ".bugx").resolve()
    source: list[str] = []
    runtime_state: list[str] = []
    for rel in paths:
        try:
            candidate = (Path(root) / rel).resolve()
        except OSError:
            candidate = Path(root) / rel
        if candidate == runtime_root or runtime_root in candidate.parents:
            runtime_state.append(rel)
        else:
            source.append(rel)
    return source, runtime_state


def capture_git_state(root: Path) -> dict[str, Any]:
    """Capture a bounded read-only Git snapshot.

    Returns ``repo_root``/``head``/``dirty_paths`` plus ``scan`` in
    ``ok|timeout|error`` and a human-readable ``error`` when scanning fails.
    """
    root = Path(root)
    result: dict[str, Any] = {
        "repo_root": None,
        "head": None,
        "dirty_paths": None,
        "scan": "error",
        "error": None,
    }
    try:
        top_proc = _run_git(root, "rev-parse", "--show-toplevel")
        head_proc = _run_git(root, "rev-parse", "HEAD")
        status_proc = _run_git(
            root, "status", "--porcelain=v1", "--untracked-files=all", "-z",
        )
    except subprocess.TimeoutExpired:
        result["scan"] = "timeout"
        result["error"] = "git probe timed out"
        return result
    except OSError as exc:
        result["error"] = f"git probe failed: {exc}"
        return result

    if top_proc.returncode == 0:
        result["repo_root"] = top_proc.stdout.decode("utf-8", "replace").strip() or None
    if head_proc.returncode == 0:
        result["head"] = head_proc.stdout.decode("utf-8", "replace").strip() or None
    if status_proc.returncode != 0:
        result["error"] = (
            status_proc.stderr.decode("utf-8", "replace").strip()
            or "git status failed"
        )
        return result
    paths = parse_porcelain_paths(status_proc.stdout)
    if paths is None:
        result["error"] = "git status porcelain parse failed"
        return result
    result["dirty_paths"] = paths
    result["scan"] = "ok"
    return result


def worktree_digest(root: Path, paths: list[str]) -> tuple[str | None, str]:
    """Hash dirty paths without following symlinks; bounded by files and bytes.

    Returns ``(digest, status)`` where status is one of
    ``ok|skipped_bounds|skipped_missing|skipped_non_file``.  Missing and
    non-file entries are still encoded into the digest so the path set itself
    remains bound; only the byte budget aborts the digest.
    """
    if not paths:
        return None, "ok"
    if len(paths) > _MAX_DIRTY_FILES:
        return None, "skipped_bounds"

    digest = hashlib.sha256()
    total = 0
    status = "ok"
    for rel in sorted(paths):
        path = Path(root) / rel
        try:
            if path.is_symlink():
                status = "skipped_non_file"
                digest.update(rel.encode("utf-8", "surrogateescape"))
                digest.update(b"\0symlink\0")
                continue
            if not path.is_file():
                status = "skipped_missing" if not path.exists() else "skipped_non_file"
                digest.update(rel.encode("utf-8", "surrogateescape"))
                digest.update(b"\0missing\0" if not path.exists() else b"\0nonfile\0")
                continue
            size = path.stat().st_size
            if total + size > _MAX_DIGEST_BYTES:
                return None, "skipped_bounds"
            total += size
            file_digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    file_digest.update(chunk)
            digest.update(rel.encode("utf-8", "surrogateescape"))
            digest.update(b"\0")
            digest.update(str(size).encode("ascii"))
            digest.update(b"\0")
            digest.update(file_digest.digest())
        except OSError:
            status = "skipped_missing"
            digest.update(rel.encode("utf-8", "surrogateescape"))
            digest.update(b"\0missing\0")
    return digest.hexdigest(), status
