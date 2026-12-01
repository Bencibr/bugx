#!/usr/bin/env python3
"""跨轮 coverage 聚合（DOC-STORAGE-V2 / 跨轮口径收口）。

只读扫描项目内全部 polling lifecycle 的 supervisor 快照（含 coverage sidecar
感知），按「新 lifecycle 覆盖旧值」合并出项目视角的去重口径；给 coverage CLI
的 status/check 提供跨轮汇总，消除「只看当前轮」的口径缺口。
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

_STATUS_KEYS = (
    "covered", "pending", "unverified", "partial",
    "blocked", "stale", "removed", "superseded", "corrupted",
)


def _load_state(path: Path) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    coverage = payload.get("coverage")
    if not isinstance(coverage, dict) and payload.get("coverage_sha256"):
        from core.supervisor.state_store import read_coverage_for

        coverage = read_coverage_for(path, int(payload.get("revision") or 0)) or {}
    payload["_coverage"] = coverage if isinstance(coverage, dict) else {}
    return payload


def aggregate(root: Path) -> dict[str, object]:
    """返回 {"rounds": [每轮计数], "merged": {状态: 数}, "merged_*": 总量}。"""
    root = Path(root)
    states = sorted(
        root.glob(".bugx/pollings/*/lifecycles/*/state/supervisor.json"),
        key=lambda p: p.stat().st_mtime,
    )
    rows: list[dict[str, object]] = []
    merged: dict[str, str] = {}
    for sp in states:
        payload = _load_state(sp)
        if payload is None:
            continue
        coverage = payload["_coverage"]
        counts = Counter(str(v) for v in coverage.values())
        row: dict[str, object] = {
            "polling": sp.parts[-5],
            "lifecycle": sp.parts[-3],
            "revision": payload.get("revision"),
            "total": len(coverage),
        }
        for key in _STATUS_KEYS:
            row[key] = counts.get(key, 0)
        rows.append(row)
        merged.update(coverage)
    merged_counts = Counter(str(v) for v in merged.values())
    out: dict[str, object] = {
        "rounds": rows,
        "merged": {key: merged_counts.get(key, 0) for key in _STATUS_KEYS},
        "merged_total": len(merged),
    }
    out["merged_covered"] = merged_counts.get("covered", 0)
    return out
