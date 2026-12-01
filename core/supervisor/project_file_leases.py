#!/usr/bin/env python3
"""core/supervisor/project_file_leases.py - 项目级跨 Lifecycle 读写文件租约 (DOC-010 S1)。

将 ``file:<source>`` 在途互斥锁从单个 lifecycle 的 ``supervisor.json`` 提升到
项目级 ``.bugx/locks/active-file-leases.json``，消除多个 polling/lifecycle 并发
命中同一源文件时的竞态冲突。

并发契约：
- **RW 互斥**：同文件允许多个 ``read`` 租约并发；``write`` 租约与同文件任何
  ``read`` / ``write`` 租约严格互斥；同一 ``lease_id`` 重入幂等。
- **全局锁序**：``merge.lock`` → ``supervisor.json.lock`` →
  ``active-file-leases.json.lock`` → ``shared-coverage.json.lock``。
- **死进程懒回收**：每次读写锁内自动清理过期（``now >= lease_expires_at``）与
  已死亡 PID（含 ``process_start_token`` 防 PID 复用）的残留租约。
- **围栏释放**：释放时按 ``lease_id`` 强匹配，杜绝跨 worker 误删他人租约。
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from core import secure_atomic
from core.supervisor import host_registry
from core.supervisor_types.exceptions import ClaimRejected, WorkspacePathError
from core.supervisor_types.target_fingerprint import process_start_token as _current_process_token

_SCHEMA_VERSION = 1
_LEASES_FILENAME = "active-file-leases.json"
_LEASES_LOCK_FILENAME = "active-file-leases.json.lock"
_VALID_MODES = frozenset({"read", "write"})


def project_leases_path(workspace_root: Path, *, state_path: Path | None = None) -> Path:
    """Resolve the project-level active file leases ledger path."""
    del state_path
    root = Path(workspace_root).resolve()
    bugx_dir = root / ".bugx"
    if bugx_dir.is_symlink():
        raise WorkspacePathError(f".bugx 不能为符号链接: {bugx_dir}")
    return bugx_dir / "locks" / _LEASES_FILENAME


def _leases_lock_path(leases_path: Path) -> Path:
    return leases_path.with_name(_LEASES_LOCK_FILENAME)


def _normalize_file_key(raw: str) -> str:
    text = str(raw).strip()
    if not text:
        return ""
    if text.startswith("file:"):
        text = text[5:].strip()
    text = text.replace("\\", "/").lstrip("./")
    return f"file:{text}" if text else ""


def _read_unlocked(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise WorkspacePathError(f"拒绝读取符号链接项目级文件租约表: {path}")
    if not path.is_file():
        return {"schema_version": _SCHEMA_VERSION, "leases": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {"schema_version": _SCHEMA_VERSION, "leases": {}}
    if not isinstance(data, dict) or not isinstance(data.get("leases"), dict):
        return {"schema_version": _SCHEMA_VERSION, "leases": {}}
    return data


def _write_unlocked(path: Path, leases: Mapping[str, Mapping[str, Any]], now: float) -> None:
    if path.is_symlink():
        raise WorkspacePathError(f"拒绝写入符号链接项目级文件租约表: {path}")
    payload = {
        "schema_version": _SCHEMA_VERSION,
        "updated_at": float(now),
        "leases": {str(k): dict(v) for k, v in sorted(leases.items())},
    }
    secure_atomic.atomic_write_json(path, payload, mode=0o600, parent_mode=0o700, indent=2)


def _is_entry_dead(entry: Mapping[str, Any], now: float) -> bool:
    expires_at = entry.get("lease_expires_at")
    try:
        if expires_at is not None and float(now) >= float(expires_at):
            return True
    except (TypeError, ValueError):
        return True
    pid = entry.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        if not host_registry._pid_alive(pid):
            return True
        recorded_token = entry.get("process_start_token")
        if isinstance(recorded_token, str) and recorded_token.strip():
            live_token = _current_process_token(pid)
            if live_token and live_token != recorded_token:
                return True
    raw_state_path = entry.get("state_path")
    if isinstance(raw_state_path, str) and raw_state_path.strip():
        sp = Path(raw_state_path.strip())
        if not sp.exists():
            return True
        try:
            state_data = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            state_data = None
        if isinstance(state_data, Mapping):
            status = str(state_data.get("status") or "").strip().upper()
            if status in {"ABORTED", "COMPLETE", "FAILED"}:
                return True
            claims = state_data.get("claims")
            if isinstance(claims, Mapping):
                wid = str(entry.get("worker_id") or "")
                claim = claims.get(wid)
                if not isinstance(claim, Mapping):
                    return True
                if str(claim.get("state") or "") != "active":
                    return True
                claim_lid = str(claim.get("lease_id") or "")
                entry_lid = str(entry.get("lease_id") or "")
                if claim_lid and entry_lid and claim_lid != entry_lid:
                    return True
    return False


def _scavenge_unlocked(leases: dict[str, dict[str, Any]], now: float) -> list[str]:
    reclaimed: list[str] = []
    for lease_id, entry in list(leases.items()):
        if not isinstance(entry, Mapping) or _is_entry_dead(entry, now):
            leases.pop(lease_id, None)
            reclaimed.append(lease_id)
    return reclaimed


def acquire_project_file_leases(
    workspace_root: Path,
    *,
    lease_id: str,
    worker_id: str,
    file_keys: Iterable[str],
    mode: str,
    lease_expires_at: float,
    owner_host_id: str | None = None,
    lifecycle_id: str | None = None,
    pid: int | None = None,
    process_start_token: str | None = None,
    worktree_path: str | None = None,
    state_path: Path | None = None,
    now: float | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Atomically acquire project-level RW file leases across lifecycles.

    Raises :class:`ClaimRejected` when any requested file conflicts with a live
    lease held by another ``lease_id``.
    """
    normalized_mode = str(mode).strip().lower()
    if normalized_mode not in _VALID_MODES:
        raise ValueError(f"无效的文件租约模式: {mode!r}（仅允许 read/write）")
    lid = str(lease_id).strip()
    if not lid:
        raise ValueError("lease_id 不能为空")
    keys = tuple(dict.fromkeys(k for k in (_normalize_file_key(raw) for raw in file_keys) if k))
    if not keys:
        return {"acquired": [], "reclaimed": [], "lease_id": lid, "mode": normalized_mode}

    ts = time.time() if now is None else float(now)
    path = project_leases_path(workspace_root, state_path=state_path)
    with secure_atomic.file_lock(_leases_lock_path(path), shared=False, mode="wait", timeout=timeout):
        data = _read_unlocked(path)
        leases: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (data.get("leases") or {}).items()
            if isinstance(v, Mapping)
        }
        reclaimed = _scavenge_unlocked(leases, ts)

        requested_set = set(keys)
        conflicts: list[str] = []
        for other_id, entry in leases.items():
            if other_id == lid:
                continue
            other_files = set(str(f) for f in (entry.get("file_keys") or ()))
            overlap = requested_set & other_files
            if not overlap:
                continue
            other_mode = str(entry.get("mode") or "write")
            if normalized_mode == "read" and other_mode == "read":
                continue
            holder = entry.get("owner_host_id") or entry.get("worker_id") or other_id
            for fk in sorted(overlap):
                conflicts.append(f"{fk} (held by {holder}, mode={other_mode}, lease={other_id[:8]})")

        if conflicts:
            if reclaimed:
                _write_unlocked(path, leases, ts)
            raise ClaimRejected(
                "项目级文件租约冲突（资源组正在被其他 worker 使用）: " + "; ".join(conflicts)
            )

        leases[lid] = {
            "lease_id": lid,
            "worker_id": str(worker_id),
            "owner_host_id": (str(owner_host_id).strip() if isinstance(owner_host_id, str) and owner_host_id.strip() else None),
            "lifecycle_id": (str(lifecycle_id).strip() if isinstance(lifecycle_id, str) and lifecycle_id.strip() else None),
            "mode": normalized_mode,
            "file_keys": list(keys),
            "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None,
            "process_start_token": process_start_token,
            "worktree_path": (str(worktree_path) if worktree_path else None),
            "state_path": (str(Path(state_path).resolve()) if state_path is not None else None),
            "acquired_at": ts,
            "lease_expires_at": float(lease_expires_at),
        }
        _write_unlocked(path, leases, ts)
        return {
            "acquired": list(keys),
            "reclaimed": reclaimed,
            "lease_id": lid,
            "mode": normalized_mode,
        }


def renew_project_file_leases(
    workspace_root: Path,
    *,
    lease_id: str,
    lease_expires_at: float,
    state_path: Path | None = None,
    now: float | None = None,
    timeout: float = 10.0,
) -> bool:
    """Extend TTL for an existing lease_id if present."""
    lid = str(lease_id).strip()
    if not lid:
        return False
    ts = time.time() if now is None else float(now)
    path = project_leases_path(workspace_root, state_path=state_path)
    if not path.exists():
        return False
    with secure_atomic.file_lock(_leases_lock_path(path), shared=False, mode="wait", timeout=timeout):
        data = _read_unlocked(path)
        leases: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (data.get("leases") or {}).items()
            if isinstance(v, Mapping)
        }
        reclaimed = _scavenge_unlocked(leases, ts)
        entry = leases.get(lid)
        if entry is None:
            if reclaimed:
                _write_unlocked(path, leases, ts)
            return False
        entry["lease_expires_at"] = float(lease_expires_at)
        entry["renewed_at"] = ts
        _write_unlocked(path, leases, ts)
        return True


def release_project_file_leases(
    workspace_root: Path,
    *,
    lease_ids: Iterable[str],
    state_path: Path | None = None,
    now: float | None = None,
    timeout: float = 10.0,
) -> list[str]:
    """Release project-level file leases strictly matching the given lease_ids."""
    targets = {str(lid).strip() for lid in lease_ids if str(lid).strip()}
    if not targets:
        return []
    ts = time.time() if now is None else float(now)
    path = project_leases_path(workspace_root, state_path=state_path)
    if not path.exists():
        return []
    with secure_atomic.file_lock(_leases_lock_path(path), shared=False, mode="wait", timeout=timeout):
        data = _read_unlocked(path)
        leases: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (data.get("leases") or {}).items()
            if isinstance(v, Mapping)
        }
        reclaimed = _scavenge_unlocked(leases, ts)
        released: list[str] = []
        for lid in targets:
            if lid in leases:
                leases.pop(lid, None)
                released.append(lid)
        if released or reclaimed:
            _write_unlocked(path, leases, ts)
        return released


def release_host_project_file_leases(
    workspace_root: Path,
    *,
    owner_host_id: str,
    state_path: Path | None = None,
    now: float | None = None,
    timeout: float = 10.0,
) -> list[str]:
    """Release all non-independent project file leases owned by *owner_host_id*."""
    host = str(owner_host_id).strip()
    if not host:
        return []
    ts = time.time() if now is None else float(now)
    path = project_leases_path(workspace_root, state_path=state_path)
    if not path.exists():
        return []
    with secure_atomic.file_lock(_leases_lock_path(path), shared=False, mode="wait", timeout=timeout):
        data = _read_unlocked(path)
        leases: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (data.get("leases") or {}).items()
            if isinstance(v, Mapping)
        }
        reclaimed = _scavenge_unlocked(leases, ts)
        released: list[str] = []
        for lid, entry in list(leases.items()):
            if entry.get("owner_host_id") != host:
                continue
            pid = entry.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and host_registry._pid_alive(pid):
                continue
            leases.pop(lid, None)
            released.append(lid)
        if released or reclaimed:
            _write_unlocked(path, leases, ts)
        return released


def list_project_file_leases(
    workspace_root: Path,
    *,
    state_path: Path | None = None,
    now: float | None = None,
    scavenge: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Return active project-level file leases (optionally scavenging dead entries)."""
    ts = time.time() if now is None else float(now)
    path = project_leases_path(workspace_root, state_path=state_path)
    if not path.exists():
        return {"path": str(path), "active_count": 0, "leases": [], "reclaimed": []}
    with secure_atomic.file_lock(_leases_lock_path(path), shared=False, mode="wait", timeout=timeout):
        data = _read_unlocked(path)
        leases: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in (data.get("leases") or {}).items()
            if isinstance(v, Mapping)
        }
        reclaimed = _scavenge_unlocked(leases, ts) if scavenge else []
        if reclaimed:
            _write_unlocked(path, leases, ts)
        return {
            "path": str(path),
            "active_count": len(leases),
            "leases": [leases[k] for k in sorted(leases)],
            "reclaimed": reclaimed,
        }


__all__ = [
    "acquire_project_file_leases",
    "list_project_file_leases",
    "project_leases_path",
    "release_host_project_file_leases",
    "release_project_file_leases",
    "renew_project_file_leases",
]
