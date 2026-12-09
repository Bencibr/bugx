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


_HIGH_RISK_PATH_TOKENS = (
    "auth", "login", "admin", "rbac", "acl", "permission", "role", "token",
    "jwt", "session", "oauth", "crypto", "secret", "password", "exec", "sql",
)


def _valid_git_ref(value: str | None, *, allow_space: bool = False) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.startswith("-") or "\x00" in text or ".." in text and not allow_space:
        return None
    if not allow_space and any(ch.isspace() for ch in text):
        return None
    return text


def collect_history_impact(
    root: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    tag_a: str | None = None,
    tag_b: str | None = None,
    base_ref: str | None = None,
    max_commits: int = 50,
    affected_units: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only Git history impact audit across tag ranges or time windows.

    Rejects leading-dash refs to prevent git flag injection and decodes UTF-8 paths
    with ``core.quotepath=false`` safely across Windows and POSIX.
    """
    root = Path(root)
    max_items = max(1, min(int(max_commits), 200))
    safe_tag_a = _valid_git_ref(tag_a)
    safe_tag_b = _valid_git_ref(tag_b)
    safe_base = _valid_git_ref(base_ref)
    safe_since = _valid_git_ref(since, allow_space=True)
    safe_until = _valid_git_ref(until, allow_space=True)

    for raw_ref, checked in ((tag_a, safe_tag_a), (tag_b, safe_tag_b), (base_ref, safe_base), (since, safe_since), (until, safe_until)):
        if raw_ref is not None and str(raw_ref).strip() and checked is None:
            return {
                "schema_version": 1,
                "status": "invalid_ref",
                "available": False,
                "error": f"非法的 Git 引用或时间参数: {raw_ref!r}",
                "changed_files": [],
                "commits": [],
                "impacted_units": [],
            }

    if not (root / ".git").exists():
        # Subdirectory inside a git repo may still work; verify via rev-parse.
        try:
            probe = _run_git(root, "rev-parse", "--is-inside-work-tree")
            if probe.returncode != 0:
                return {
                    "schema_version": 1,
                    "status": "unavailable",
                    "available": False,
                    "error": "当前目录不是 Git 仓库",
                    "changed_files": [],
                    "commits": [],
                    "impacted_units": [],
                }
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "schema_version": 1,
                "status": "unavailable",
                "available": False,
                "error": str(exc),
                "changed_files": [],
                "commits": [],
                "impacted_units": [],
            }

    changed_files: list[dict[str, str]] = []
    commits: list[dict[str, str]] = []
    mode = "commit_window"

    try:
        if safe_tag_a:
            target_b = safe_tag_b or "HEAD"
            mode = f"tag_diff:{safe_tag_a}..{target_b}"
            diff_proc = _run_git(
                root, "-c", "core.quotepath=false",
                "diff", "--name-status", f"{safe_tag_a}..{target_b}", "--",
            )
            if diff_proc.returncode != 0:
                return {
                    "schema_version": 1,
                    "status": "error",
                    "available": False,
                    "mode": mode,
                    "error": diff_proc.stderr.decode("utf-8", "replace").strip() or "git diff failed",
                    "changed_files": [],
                    "commits": [],
                    "impacted_units": [],
                }
            for line in diff_proc.stdout.decode("utf-8", "replace").splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    changed_files.append({"status": parts[0].strip(), "path": parts[-1].strip()})
        elif safe_base:
            mode = f"ref_diff:{safe_base}..HEAD"
            diff_proc = _run_git(
                root, "-c", "core.quotepath=false",
                "diff", "--name-status", f"{safe_base}..HEAD", "--",
            )
            if diff_proc.returncode != 0:
                return {
                    "schema_version": 1,
                    "status": "error",
                    "available": False,
                    "mode": mode,
                    "error": diff_proc.stderr.decode("utf-8", "replace").strip() or "git diff failed",
                    "changed_files": [],
                    "commits": [],
                    "impacted_units": [],
                }
            for line in diff_proc.stdout.decode("utf-8", "replace").splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    changed_files.append({"status": parts[0].strip(), "path": parts[-1].strip()})
        else:
            log_args: list[str] = [
                "-c", "core.quotepath=false",
                "log", f"-n{max_items}", "--name-status", "--pretty=format:__COMMIT__%H\t%cI\t%s",
            ]
            if safe_since:
                log_args.append(f"--since={safe_since}")
            if safe_until:
                log_args.append(f"--until={safe_until}")
            log_proc = _run_git(root, *log_args)
            if log_proc.returncode != 0:
                return {
                    "schema_version": 1,
                    "status": "error",
                    "available": False,
                    "mode": mode,
                    "error": log_proc.stderr.decode("utf-8", "replace").strip() or "git log failed",
                    "changed_files": [],
                    "commits": [],
                    "impacted_units": [],
                }
            seen_paths: dict[str, dict[str, str]] = {}
            for line in log_proc.stdout.decode("utf-8", "replace").splitlines():
                if line.startswith("__COMMIT__"):
                    fields = line[len("__COMMIT__"):].split("\t", 2)
                    if len(fields) == 3:
                        commits.append({"sha": fields[0], "date": fields[1], "subject": fields[2]})
                elif "\t" in line:
                    parts = line.split("\t")
                    if len(parts) >= 2:
                        c_path = parts[-1].strip()
                        seen_paths.setdefault(c_path, {"status": parts[0].strip(), "path": c_path})
            changed_files = list(seen_paths.values())
    except subprocess.TimeoutExpired:
        return {
            "schema_version": 1,
            "status": "timeout",
            "available": False,
            "mode": mode,
            "error": "git history probe timed out",
            "changed_files": [],
            "commits": [],
            "impacted_units": [],
        }

    changed_path_set = {item["path"] for item in changed_files}
    high_risk_changes = [
        item for item in changed_files
        if any(tok in item["path"].casefold() for tok in _HIGH_RISK_PATH_TOKENS)
    ]
    impacted_units: list[str] = []
    if affected_units:
        for unit in affected_units:
            scope = str(unit).split("::", 1)[0]
            if any(scope == p or scope.endswith(f":{p}") or p in scope for p in changed_path_set):
                impacted_units.append(str(unit))

    return {
        "schema_version": 1,
        "status": "ok",
        "available": True,
        "mode": mode,
        "changed_files": changed_files,
        "high_risk_changes": high_risk_changes,
        "commits": commits,
        "impacted_units": sorted(set(impacted_units)),
    }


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
