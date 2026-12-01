#!/usr/bin/env python3
"""lifecycle/state.json 的终态权威读写。

生命周期目录下的 ``state.json`` 是 Round 封存结果的公开记录：
``terminal=true`` 表示该 lifecycle 已终结（post/abort），不得再 start、
rebind、claim、checkpoint 或续轮。旧版本文件只有 ``state:"created"``，
按“未封存”读取；本模块不做旧格式迁移。

写入采用 ``core.secure_atomic``；封存是幂等操作：同一 outcome 重复调用
不会改写既有记录，不同 outcome 则 fail-closed。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from core import secure_atomic
from core.supervisor_types.exceptions import SupervisorError

SCHEMA_VERSION = 2
VALID_OUTCOMES = frozenset({"COMPLETE", "INCOMPLETE", "ABORTED", "FAILED"})
TERMINAL_STATE = "sealed"
DEFAULT_STATE = "created"


class LifecycleStateError(SupervisorError):
    """lifecycle state.json 缺失、损坏或语义冲突。"""


def path_for(supervisor_state_path: str | Path) -> Path:
    """返回 ``.../lifecycle-*/state/supervisor.json`` 对应的 lifecycle state.json。"""
    path = Path(supervisor_state_path)
    return path.parent.parent / "state.json"


def read(path: str | Path) -> dict[str, Any]:
    """读取 lifecycle state。

    缺失文件视为未封存；符号链接、坏 JSON、非法 terminal 字段一律
    fail-closed（调用方必须显式处理 ``LifecycleStateError``）。
    """
    target = Path(path)
    if target.is_symlink():
        raise LifecycleStateError(f"lifecycle state 是符号链接，拒绝信任: {target}")
    if not target.is_file():
        return {
            "schema_version": 1,
            "state": DEFAULT_STATE,
            "terminal": False,
        }
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LifecycleStateError(f"lifecycle state 无法读取: {target}: {exc}") from exc
    if not isinstance(payload, dict):
        raise LifecycleStateError(f"lifecycle state 必须是对象: {target}")
    terminal = payload.get("terminal", False)
    if not isinstance(terminal, bool):
        raise LifecycleStateError(f"lifecycle state.terminal 必须是布尔值: {target}")
    result = dict(payload)
    result["terminal"] = terminal
    return result


def is_terminal(path: str | Path) -> bool:
    """只读判断 lifecycle 是否已封存。"""
    return bool(read(path).get("terminal"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def seal(
    path: str | Path,
    *,
    polling_id: str | None,
    lifecycle_id: str | None,
    outcome: str,
    stop_reason: str | None = None,
    report: str | None = None,
    run_id: str | None = None,
    revision: int = 0,
    coverage: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """写入 lifecycle 终态记录；同 outcome 幂等，不同 outcome 拒绝。"""
    target = Path(path)
    if target.name != "state.json" or not target.parent.name.startswith("lifecycle-"):
        raise LifecycleStateError(
            f"拒绝把非 lifecycle 路径当作终态文件写入: {target}"
        )
    normalized = str(outcome or "").strip().upper()
    if normalized not in VALID_OUTCOMES:
        raise LifecycleStateError(
            f"非法 lifecycle outcome: {outcome!r}；允许 {sorted(VALID_OUTCOMES)}"
        )
    current = read(target)
    if current.get("terminal"):
        existing_outcome = str(current.get("outcome") or "").upper()
        if existing_outcome == normalized:
            return current
        raise LifecycleStateError(
            f"lifecycle 已封存为 {existing_outcome or 'UNKNOWN'}，拒绝改写为 {normalized}"
        )
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "polling_id": str(polling_id or ""),
        "lifecycle_id": str(lifecycle_id or ""),
        "state": TERMINAL_STATE,
        "terminal": True,
        "outcome": normalized,
        "stop_reason": str(stop_reason or ""),
        "sealed_at": _now_iso(),
        "report": str(report) if report else None,
        "run_id": str(run_id) if run_id else None,
        "revision": int(revision or 0),
        "coverage": dict(coverage or {}),
    }
    secure_atomic.atomic_write_json(
        target, payload, mode=0o600, parent_mode=0o700, indent=2,
    )
    return payload
