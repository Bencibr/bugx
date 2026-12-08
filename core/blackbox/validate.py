#!/usr/bin/env python3
"""独立双跑校验：只判断"同一用例两次执行是否稳定复现"。

输出不等于 Finding 确认；它只产出差分观测，供 finding_confirmation
作为证据通道之一，绝不自行宣称 confirmed。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.blackbox.contracts import (
    SCHEMA_VALIDATION,
    BlackboxError,
    stable_id,
    validate_validation,
)
from core.blackbox.fsutil import write_json
from core.blackbox.runner import run_case


def _failed(report: dict[str, Any]) -> list[str]:
    return sorted(item["id"] for item in report["assertions"] if item["status"] == "FAIL")


def validate_reproduction(
    case: dict[str, Any],
    *,
    out_dir: str | Path,
    repeat: int = 2,
    timeout_ms: int = 10000,
) -> dict[str, Any]:
    if repeat != 2:
        raise BlackboxError("validation requires exactly two independent runs")
    directory = Path(out_dir).expanduser().resolve()
    runs = []
    for index in (1, 2):
        report = run_case(case, out_dir=directory / f"run-{index}", timeout_ms=timeout_ms)
        runs.append({
            "run": index,
            "status": report["status"],
            "failed_assertions": _failed(report),
            "url": report["evidence"]["url"],
            "dom_sha256": report["evidence"]["dom_sha256"],
        })

    first, second = runs
    if first["status"] == "BLOCKED" and second["status"] == "BLOCKED":
        verdict, reason = "BLOCKED", "both runs were blocked before assertions"
    elif first["status"] != second["status"]:
        verdict, reason = "FLAKY", "run status differs between the two executions"
    elif first["status"] == "PASS":
        verdict, reason = "NOT_REPRODUCIBLE", "both runs passed; the case does not reproduce a failure"
    elif first["failed_assertions"] != second["failed_assertions"]:
        verdict, reason = "FLAKY", "failed assertion sets differ between runs"
    elif not first["failed_assertions"]:
        verdict, reason = "FLAKY", "no failed assertion was observed"
    else:
        verdict, reason = "CONFIRMED_DETERMINISTIC", "both runs failed the same assertions"

    report = {
        "schema_version": SCHEMA_VALIDATION,
        "validation_id": stable_id("V", {"case": case["case_id"], "runs": runs}),
        "case_id": case["case_id"],
        "target": case["target"]["url"],
        "runs": runs,
        "verdict": verdict,
        "reason": reason,
    }
    validate_validation(report)
    write_json(directory, "validation.json", report)
    return report
