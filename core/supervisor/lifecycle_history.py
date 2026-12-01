#!/usr/bin/env python3
"""跨 Session/Round 的只读历史视图。

只读取 lifecycle 目录下的小文件（``state.json`` / ``runtime.json`` /
``report.md`` 的存在性），**绝不读取**可能达到 MB 级的 ``supervisor.json``。

优先级：
1. lifecycle ``state.json`` 的本方案终态字段（权威）；
2. 缺失时退回 ``runtime.json``（旧轮次只有 runtime 终态），标记
   ``source="runtime"`` / ``legacy=true``；
3. 都没有时给出 ``legacy=true`` 的空记录。

该模块不参与任何门禁/调度决策。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

_POLLING_RE = re.compile(r"^polling-(\d{6})$")
_LIFECYCLE_RE = re.compile(r"^lifecycle-(\d{6})$")
_MAX_JSON_BYTES = 65536
# runtime.json 会随 life_runs/history 增长（实测 1.2 MB+），但仍远小于
# supervisor.json；历史视图按 30 秒缓存，避免每次 status 轮询重读多轮大文件。
_MAX_RUNTIME_BYTES = 8 * 1024 * 1024
_DEFAULT_LIMIT = 20
_CACHE_TTL_SECONDS = 30.0
_CACHE: dict[str, tuple[float, list[tuple[tuple[int, int], dict[str, object]]]]] = {}


def _read_small_json(path: Path) -> dict[str, Any] | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        if path.stat().st_size > _MAX_JSON_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_runtime_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        if path.stat().st_size > _MAX_RUNTIME_BYTES:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _report_path(lifecycle_root: Path, state: MappingLike, runtime: MappingLike) -> Path | None:
    raw = state.get("report") or runtime.get("lifecycle_last_report")
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw).expanduser()
        return candidate if candidate.is_file() else None
    fallback = lifecycle_root / "report.md"
    return fallback if fallback.is_file() else None


MappingLike = dict[str, Any]


def _entry_for(lifecycle_root: Path, polling_id: str, lifecycle_id: str) -> dict[str, object] | None:
    lifecycle_no_match = _LIFECYCLE_RE.match(lifecycle_id)
    if lifecycle_no_match is None:
        return None
    state = _read_small_json(lifecycle_root / "state.json") or {}
    runtime = _read_runtime_json(lifecycle_root / "state" / "runtime.json")
    report = _report_path(lifecycle_root, state, runtime)
    terminal = state.get("terminal")
    source = "state"
    legacy = False
    outcome = state.get("outcome")
    stop_reason = state.get("stop_reason")
    sealed_at = state.get("sealed_at")
    coverage = state.get("coverage")
    if not isinstance(terminal, bool):
        # 旧轮次：state.json 只有 state="created"；用 runtime 推断展示终态。
        source = "runtime"
        legacy = True
        rt_active = runtime.get("active")
        rt_state = str(runtime.get("state") or "")
        terminal = bool(runtime.get("lifecycle_terminal")) or (
            rt_active is False and rt_state in {"completed", "aborted"}
        )
        outcome = runtime.get("lifecycle_outcome")
        stop_reason = runtime.get("lifecycle_stop_reason")
        sealed_at = None
        coverage = None
    return {
        "polling_id": polling_id,
        "lifecycle_id": lifecycle_id,
        "lifecycle_no": int(lifecycle_no_match.group(1)),
        "terminal": bool(terminal),
        "outcome": outcome,
        "stop_reason": stop_reason,
        "sealed_at": sealed_at,
        "report": str(report) if report is not None else state.get("report"),
        "report_exists": report is not None,
        "coverage": coverage,
        "active": bool(runtime.get("active")),
        "source": source,
        "legacy": legacy,
    }


def collect_lifecycle_history(
    root: Path,
    *,
    limit: int = _DEFAULT_LIMIT,
    max_age_seconds: float = _CACHE_TTL_SECONDS,
) -> dict[str, object]:
    """按 polling/lifecycle 倒序返回最近 ``limit`` 条历史记录。

    历史只在终态变化时更新，读取 runtime.json 又可能达到 MB 级；因此按
    项目根做有界 TTL 缓存（默认 30 秒）。``max_age_seconds<=0`` 强制重扫。
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        limit = _DEFAULT_LIMIT
    cache_key = str(Path(root).resolve())
    now = time.monotonic()
    if max_age_seconds > 0:
        cached = _CACHE.get(cache_key)
        if cached is not None and now - cached[0] <= max_age_seconds:
            all_entries = cached[1]
            selected = [entry for _, entry in all_entries[:limit]]
            return {
                "entries": selected,
                "total": len(all_entries),
                "truncated": len(all_entries) > len(selected),
            }
    pollings_root = Path(root) / ".bugx" / "pollings"
    if pollings_root.is_symlink() or not pollings_root.is_dir():
        return {"entries": [], "total": 0, "truncated": False}
    entries: list[tuple[tuple[int, int], dict[str, object]]] = []
    try:
        polling_dirs = list(pollings_root.iterdir())
    except OSError:
        return {"entries": [], "total": 0, "truncated": False}
    for polling_dir in polling_dirs:
        if polling_dir.is_symlink() or not polling_dir.is_dir():
            continue
        match = _POLLING_RE.match(polling_dir.name)
        if match is None:
            continue
        polling_no = int(match.group(1))
        lifecycles_root = polling_dir / "lifecycles"
        if lifecycles_root.is_symlink() or not lifecycles_root.is_dir():
            continue
        try:
            lifecycle_dirs = list(lifecycles_root.iterdir())
        except OSError:
            continue
        for lifecycle_dir in lifecycle_dirs:
            if lifecycle_dir.is_symlink() or not lifecycle_dir.is_dir():
                continue
            entry = _entry_for(lifecycle_dir, polling_dir.name, lifecycle_dir.name)
            if entry is None:
                continue
            entries.append(((polling_no, int(entry["lifecycle_no"])), entry))
    entries.sort(key=lambda item: item[0], reverse=True)
    if max_age_seconds > 0:
        _CACHE[cache_key] = (now, entries)
    selected = [entry for _, entry in entries[:limit]]
    return {
        "entries": selected,
        "total": len(entries),
        "truncated": len(entries) > len(selected),
    }
