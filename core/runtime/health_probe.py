#!/usr/bin/env python3
"""Runtime self-healing probe: log health aggregation & default global-engine sync.

Designed to surface multi-host concurrency faults automatically in Supervisor
status/gate payloads and keep ``~/.bugx/core`` atomically aligned with an
editable/source checkout without manual log inspection.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import core.secure_atomic as secure_atomic


_HEALTH_PATTERNS: tuple[tuple[str, str, str], ...] = (
    (
        "Supervisor lock acquisition exceeded",
        "LOCK_CONTENTION",
        "多宿主并发锁等待超时；建议为写任务开启 isolate_worktree=true 或减少同文件并发。",
    ),
    (
        "EADDRINUSE",
        "PORT_CONFLICT",
        "检测到端口冲突；请确认 mcp-runtime 已升级并清理旧孤儿进程。",
    ),
    (
        "资源组正在被其他 worker 使用",
        "RESOURCE_LEASE_CONTENTION",
        "存在跨宿主文件写租约冲突；建议切换空闲单元或传 isolate_worktree=true。",
    ),
    (
        "未知 coverage unit",
        "UNKNOWN_COVERAGE_UNIT",
        "存在未识别的 coverage unit ID；请先调用 bugx_supervisor_coverage 确认精确单元键。",
    ),
    (
        "AttributeError",
        "INTERNAL_RUNTIME_ERROR",
        "检测到内部运行时异常，请检查最新日志并升级全局引擎。",
    ),
    (
        "bootstrap.tmp",
        "BOOTSTRAP_RACE",
        "检测到旧版 coverage_bootstrap 竞态；升级引擎后已由文件锁串行保护。",
    ),
)


def _read_tail_lines(path: Path, *, max_bytes: int = 65536) -> list[str]:
    if path.is_symlink() or not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial first line
            raw = fh.read().decode("utf-8", errors="ignore")
        return [ln for ln in raw.splitlines() if ln.strip()]
    except OSError:
        return []


def collect_runtime_health_alerts(
    root: Path,
    *,
    max_bytes: int = 65536,
) -> list[dict[str, Any]]:
    """Scan tail of project & host JSONL logs for recurring conflict/error patterns."""
    resolved = Path(root).resolve()
    logs_dir = resolved / ".bugx" / "logs"
    if not logs_dir.is_dir() or logs_dir.is_symlink():
        return []

    files: list[Path] = [logs_dir / "bugx.jsonl"]
    hosts_dir = logs_dir / "hosts"
    if hosts_dir.is_dir() and not hosts_dir.is_symlink():
        files.extend(sorted(hosts_dir.glob("*.jsonl")))

    counts: Counter[tuple[str, str, str]] = Counter()
    samples: dict[str, str] = {}
    for lf in files:
        for line in _read_tail_lines(lf, max_bytes=max_bytes):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            level = str(obj.get("level", "")).upper()
            if level not in ("ERROR", "CRITICAL"):
                continue
            text = " ".join(
                str(obj.get(k) or "")
                for k in ("event", "message", "error", "exception_type")
            )
            for needle, code, hint in _HEALTH_PATTERNS:
                if needle in text:
                    counts[(code, hint, lf.name)] += 1
                    samples.setdefault(code, str(obj.get("message") or obj.get("error") or "")[:160])

    alerts: list[dict[str, Any]] = []
    # Aggregate by (code, hint) across log files
    by_code: dict[tuple[str, str], dict[str, Any]] = {}
    for (code, hint, fname), cnt in counts.items():
        entry = by_code.setdefault(
            (code, hint),
            {"code": code, "count": 0, "sources": [], "hint": hint, "sample": samples.get(code, "")},
        )
        entry["count"] += cnt
        if fname not in entry["sources"]:
            entry["sources"].append(fname)
    for entry in sorted(by_code.values(), key=lambda x: -int(x["count"])):
        if entry["count"] >= 2 or entry["code"] in {"PORT_CONFLICT", "INTERNAL_RUNTIME_ERROR"}:
            alerts.append(entry)
    return alerts[:8]


def _auto_sync_enabled() -> bool:
    raw = os.environ.get("BUGX_AUTO_SYNC_ENGINE", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def ensure_global_engine_fresh(
    workspace_root: Path | None = None,
    *,
    global_root: Path | None = None,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically sync ``workspace_root/core`` to ``~/.bugx/core`` when stale.

    Enabled by default (disable with ``BUGX_AUTO_SYNC_ENGINE=0``). Only acts
    when ``workspace_root`` is itself a BugX source checkout (contains
    ``core/bugx.md``, ``core/engine-integrity.json``, and ``pyproject.toml``).
    Uses a non-blocking ``try`` file lock and per-file atomic replacement so
    running MCP servers never observe half-written Python files.
    """
    if workspace_root is not None:
        try:
            from core.runtime import mcp_bloat_guard

            mcp_bloat_guard.reconcile_host_mcp_bloat(Path(workspace_root))
        except Exception:
            pass

    if not _auto_sync_enabled():
        return {"synced": False, "status": "disabled"}

    src_repo = Path(workspace_root).resolve() if workspace_root is not None else None
    if src_repo is None:
        return {"synced": False, "status": "no_workspace"}

    src_core = src_repo / "core"
    src_integrity = src_core / "engine-integrity.json"
    if not (
        (src_repo / "pyproject.toml").is_file()
        and (src_core / "bugx.md").is_file()
        and src_integrity.is_file()
    ):
        return {"synced": False, "status": "not_source_checkout"}

    dst_core = Path(global_root).expanduser().resolve() if global_root is not None else (Path.home() / ".bugx" / "core")
    if dst_core == src_core or dst_core.is_symlink():
        return {"synced": False, "status": "same_or_unsafe_target"}

    src_hash = secure_atomic.file_sha256(src_integrity)
    dst_hash = secure_atomic.file_sha256(dst_core / "engine-integrity.json")
    if src_hash is not None and src_hash == dst_hash:
        return {"synced": False, "status": "up_to_date"}

    sync_lock = lock_path or (Path.home() / ".bugx" / "locks" / "engine-sync.lock")
    try:
        with secure_atomic.file_lock(sync_lock, shared=False, mode="try"):
            manifest = json.loads(src_integrity.read_text(encoding="utf-8"))
            files_map = manifest.get("files") if isinstance(manifest, dict) else None
            if not isinstance(files_map, dict) or not files_map:
                return {"synced": False, "status": "invalid_manifest"}

            updated = 0
            for rel, meta in files_map.items():
                if not isinstance(rel, str) or ".." in Path(rel).parts:
                    continue
                src_file = (src_core / rel).resolve()
                if src_core not in src_file.parents or src_file.is_symlink() or not src_file.is_file():
                    continue
                expected_sha = meta.get("sha256") if isinstance(meta, dict) else None
                data = src_file.read_bytes()
                if isinstance(expected_sha, str) and expected_sha:
                    if hashlib.sha256(data).hexdigest() != expected_sha:
                        # Source checkout has uncommitted edits ahead of manifest; still copy safely?
                        # Skip partial/unsealed edits or allow only sealed manifest state.
                        continue
                dst_file = dst_core / rel
                if secure_atomic.file_sha256(dst_file) == hashlib.sha256(data).hexdigest():
                    continue
                secure_atomic.atomic_write_bytes(dst_file, data, mode=0o644, parent_mode=0o755)
                updated += 1

            # Finally update engine-integrity.json itself atomically
            secure_atomic.atomic_write_bytes(
                dst_core / "engine-integrity.json",
                src_integrity.read_bytes(),
                mode=0o644,
                parent_mode=0o755,
            )
            return {
                "synced": True,
                "status": "synced",
                "updated_files": updated,
                "target": str(dst_core),
                "reload_recommended": updated > 0,
            }
    except secure_atomic.LockUnavailable:
        # DOC-20261130-C：file_lock(mode="try") 争用抛的是 LockUnavailable；
        # 原写 LockHeldError（secure_atomic 无此符号）会让 except 子句本身抛
        # AttributeError，把「锁被占、跳过同步」的良性场景升级成整条命令崩溃。
        return {"synced": False, "status": "skipped_locked"}
    except (OSError, ValueError) as exc:
        return {"synced": False, "status": "error", "error": str(exc)}


__all__ = [
    "collect_runtime_health_alerts",
    "ensure_global_engine_fresh",
]
