#!/usr/bin/env python3
"""多面统一报告：只聚合既有 verdict 与证据引用，不产生新结论。

每个证据引用都必须能在磁盘上重算 SHA-256；缺失或哈希不符直接拒绝，
防止报告里出现"看起来有证据"的幽灵条目。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from core.blackbox.contracts import (
    SCHEMA_REPORT,
    BlackboxError,
    canonical_json,
    stable_id,
    utc_now,
    validate_report,
)
from core.blackbox.fsutil import sha256_file, write_json

_STATUS_ORDER = ("FAIL", "BLOCKED", "UNVERIFIED", "PASS")


def _evidence(path: str | Path) -> dict[str, str]:
    target = Path(path).expanduser().resolve()
    if not target.is_file():
        raise BlackboxError(f"report evidence is missing: {target}")
    return {"path": str(target), "sha256": sha256_file(target)}


def _finding_key(finding: Any) -> str:
    try:
        return canonical_json(finding)
    except (TypeError, ValueError):
        return repr(finding)


def _validated_status(value: str) -> str:
    if value not in _STATUS_ORDER:
        raise BlackboxError(f"unsupported surface status: {value}")
    return value


def _merged_status(left: str, right: str) -> str:
    left = _validated_status(left)
    right = _validated_status(right)
    return left if _STATUS_ORDER.index(left) <= _STATUS_ORDER.index(right) else right


def build_report(
    target: str,
    *,
    items: Iterable[Mapping[str, Any]],
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """items: {surface, status, oracle?, evidence_paths?, findings?}。

    同一 surface 的多条产物按最坏状态合并、证据取并集、findings 去重后拼接；
    两个非空且不一致的 oracle 直接拒绝，不做静默选择。
    """
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        surface = str(item.get("surface") or "")
        status = _validated_status(str(item.get("status") or "UNVERIFIED"))
        entry = merged.get(surface)
        if entry is None:
            entry = {
                "surface": surface,
                "status": status,
                "oracle": None,
                "evidence_paths": [],
                "findings": [],
                "finding_keys": set(),
            }
            merged[surface] = entry
            order.append(surface)
        else:
            entry["status"] = _merged_status(entry["status"], status)
        oracle = item.get("oracle")
        if oracle is not None:
            if entry["oracle"] is None:
                entry["oracle"] = oracle
            elif entry["oracle"] != oracle:
                raise BlackboxError(f"conflicting oracles for surface: {surface}")
        for path in item.get("evidence_paths") or []:
            if path not in entry["evidence_paths"]:
                entry["evidence_paths"].append(path)
        for finding in item.get("findings") or []:
            key = _finding_key(finding)
            if key not in entry["finding_keys"]:
                entry["finding_keys"].add(key)
                entry["findings"].append(finding)

    surfaces = [
        {
            "surface": surface,
            "status": merged[surface]["status"],
            "oracle": merged[surface]["oracle"],
            "evidence": [_evidence(path) for path in merged[surface]["evidence_paths"]],
            "findings": merged[surface]["findings"],
        }
        for surface in order
    ]
    if not surfaces:
        raise BlackboxError("report requires at least one surface")
    statuses = {item["status"] for item in surfaces}
    status = next((value for value in _STATUS_ORDER if value in statuses), "UNVERIFIED")
    report = {
        "schema_version": SCHEMA_REPORT,
        "report_id": stable_id("BR", {"target": target, "surfaces": surfaces}),
        "target": target,
        "generated_at": utc_now(),
        "surfaces": surfaces,
        "summary": {
            "status": status,
            "surfaces_total": len(surfaces),
            "failed": sum(1 for item in surfaces if item["status"] == "FAIL"),
            "blocked": sum(1 for item in surfaces if item["status"] == "BLOCKED"),
            "unverified": sum(1 for item in surfaces if item["status"] == "UNVERIFIED"),
        },
    }
    validate_report(report)
    if out_dir is not None:
        write_json(out_dir, "blackbox-report.json", report)
    return report
