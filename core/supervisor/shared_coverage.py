#!/usr/bin/env python3
"""core/supervisor/shared_coverage.py - 多宿主 / 跨 Lifecycle 实时共享覆盖进度存储。

解决同一项目下多个宿主或不同 polling/lifecycle 并发挖掘时，各宿主各自维护
独立 ``supervisor.json`` 导致覆盖进度割裂（例如 A 显示 30/100、B 显示 10/100
而非统一 40/100）与重复派发同一单元的问题。

锁与落盘原语统一复用 :mod:`core.secure_atomic`（DOC-010 S1：消除裸
``fcntl.flock`` 在 Windows 上静默退化为无锁的问题）。
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from core import secure_atomic
from core.supervisor_types.target_fingerprint import (
    disjoint_scoped_units,
    git_diff_paths,
    git_tree_oid,
)

_TERMINAL_SHARED_STATES = frozenset({"covered", "not_applicable"})
_SCHEMA_VERSION = 1


def shared_coverage_path(workspace_root: Path, *, state_path: Path | None = None) -> Path:
    """Resolve the project-level shared coverage file path."""
    bugx_dir = workspace_root / ".bugx"
    if bugx_dir.is_dir() and not bugx_dir.is_symlink():
        return bugx_dir / "evidence" / "shared-coverage.json"
    if state_path is not None:
        return state_path.parent / "shared-coverage.json"
    return bugx_dir / "evidence" / "shared-coverage.json"


def _read_payload(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {"schema_version": _SCHEMA_VERSION, "units": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {"schema_version": _SCHEMA_VERSION, "units": {}}
    if not isinstance(data, dict) or not isinstance(data.get("units"), dict):
        return {"schema_version": _SCHEMA_VERSION, "units": {}}
    return data


def record_shared_coverage(
    workspace_root: Path,
    updates: Mapping[str, str],
    *,
    target_fingerprint: str | None,
    state_path: Path | None = None,
    lifecycle_id: str | None = None,
) -> None:
    """Persist terminal unit coverage states to the project-level shared store."""
    terminal_updates = {
        str(unit): str(status)
        for unit, status in updates.items()
        if str(unit).strip() and str(status) in _TERMINAL_SHARED_STATES
    }
    if not terminal_updates:
        return
    path = shared_coverage_path(workspace_root, state_path=state_path)
    if path.is_symlink() or path.parent.is_symlink():
        return
    tree_oid = git_tree_oid(workspace_root)
    now = time.time()
    lock_path = path.with_suffix(".json.lock")
    with secure_atomic.file_lock(lock_path, shared=False, mode="wait", timeout=10.0):
        payload = _read_payload(path)
        units = dict(payload.get("units") or {})
        for unit, status in terminal_updates.items():
            units[unit] = {
                "status": status,
                "target_fingerprint": target_fingerprint or "",
                "git_tree_oid": tree_oid or "",
                "lifecycle_id": lifecycle_id or "",
                "updated_at": now,
            }
        payload = {"schema_version": _SCHEMA_VERSION, "units": units}
        secure_atomic.atomic_write_json(path, payload, mode=0o600, parent_mode=0o700, indent=None)


def purge_shared_coverage(
    workspace_root: Path,
    unit_ids: Iterable[str],
    *,
    state_path: Path | None = None,
) -> list[str]:
    """DOC-20261130-E：从项目级共享覆盖 store 移除指定单元（失效 tombstone）。

    ``_merge_shared_coverage`` 只把共享条目合并进 pending/stale 单元——若
    ``invalidate_coverage`` 只做 covered→pending 而共享层仍留着 covered 条目，
    下一次 status 就会把单元**复活**成 covered（无本 lifecycle 证据），结算
    永久 ``missing=[...]`` 死锁（实测）。删除条目 = 无可合并 = 失效语义在
    共享层同样成立。返回实际删除的单元列表（排序）。
    """
    wanted = {str(u).strip() for u in unit_ids if str(u).strip()}
    if not wanted:
        return []
    path = shared_coverage_path(workspace_root, state_path=state_path)
    if path.is_symlink() or not path.is_file():
        return []
    lock_path = path.with_suffix(".json.lock")
    removed: list[str] = []
    with secure_atomic.file_lock(lock_path, shared=False, mode="wait", timeout=10.0):
        payload = _read_payload(path)
        units = dict(payload.get("units") or {})
        for unit in wanted:
            if units.pop(unit, None) is not None:
                removed.append(unit)
        if removed:
            payload = {"schema_version": _SCHEMA_VERSION, "units": units}
            secure_atomic.atomic_write_json(
                path, payload, mode=0o600, parent_mode=0o700, indent=None,
            )
    return sorted(removed)


def load_valid_shared_coverage(
    workspace_root: Path,
    *,
    current_fingerprint: str | None,
    candidate_units: Iterable[str] | None = None,
    state_path: Path | None = None,
) -> dict[str, str]:
    """Return shared terminal coverage states still valid for the current target."""
    path = shared_coverage_path(workspace_root, state_path=state_path)
    if path.is_symlink() or not path.is_file():
        return {}
    payload = _read_payload(path)
    units_map = payload.get("units")
    if not isinstance(units_map, Mapping) or not units_map:
        return {}

    allowed = set(candidate_units) if candidate_units is not None else None
    current_tree = git_tree_oid(workspace_root)
    diff_cache: dict[str, set[str] | None] = {}
    valid: dict[str, str] = {}

    for unit, meta in units_map.items():
        if allowed is not None and unit not in allowed:
            continue
        if not isinstance(meta, Mapping):
            continue
        status = meta.get("status")
        if status not in _TERMINAL_SHARED_STATES:
            continue
        rec_fp = str(meta.get("target_fingerprint") or "")
        if current_fingerprint and rec_fp == current_fingerprint:
            valid[str(unit)] = str(status)
            continue
        rec_tree = str(meta.get("git_tree_oid") or "")
        if not rec_tree or not current_tree:
            continue
        if rec_tree not in diff_cache:
            diff_cache[rec_tree] = git_diff_paths(workspace_root, rec_tree, current_tree)
        changed = diff_cache[rec_tree]
        if changed is not None and disjoint_scoped_units(workspace_root, [str(unit)], changed):
            valid[str(unit)] = str(status)
    return valid


def shared_coverage_summary(
    workspace_root: Path,
    *,
    current_fingerprint: str | None = None,
    candidate_units: Iterable[str] | None = None,
    state_path: Path | None = None,
    validate: bool = False,
) -> dict[str, object]:
    """只读汇总项目级共享覆盖，供 status/coverage 解释“历史可继承多少”。

    原始条数总是可读；指纹有效性校验需要 git diff，实测在大型仓库可达
    秒级，因此默认关闭（``validate=False``），仅由显式调用方开启。
    校验失败返回 ``validated=false + error``，绝不向调用方抛错。
    """
    path = shared_coverage_path(workspace_root, state_path=state_path)
    payload = _read_payload(path)
    units = payload.get("units")
    if not isinstance(units, Mapping):
        units = {}
    stored_counts: Counter[str] = Counter()
    for meta in units.values():
        status = meta.get("status") if isinstance(meta, Mapping) else None
        if status:
            stored_counts[str(status)] += 1
    result: dict[str, object] = {
        "path": str(path) if path.is_file() and not path.is_symlink() else None,
        "stored_units": len(units),
        "stored_covered": int(stored_counts.get("covered", 0)),
        "by_state": dict(sorted(stored_counts.items())),
        "validated": False,
        "validation": "deferred",
        "valid_units": None,
        "valid_covered": None,
        "invalid_units": None,
    }
    if not validate:
        return result
    if not units:
        result.update(
            validated=True, validation="ok", valid_units=0, valid_covered=0,
            invalid_units=0,
        )
        return result
    try:
        valid = load_valid_shared_coverage(
            workspace_root,
            current_fingerprint=current_fingerprint,
            candidate_units=candidate_units,
            state_path=state_path,
        )
    except Exception as exc:  # noqa: BLE001 - 观测面必须保持 total
        result["error"] = str(exc)
        return result
    valid_counts = Counter(valid.values())
    result.update(
        validated=True,
        validation="ok",
        valid_units=len(valid),
        valid_covered=int(valid_counts.get("covered", 0)),
        valid_not_applicable=int(valid_counts.get("not_applicable", 0)),
        valid_by_state=dict(sorted(valid_counts.items())),
        invalid_units=max(0, len(units) - len(valid)),
    )
    return result
