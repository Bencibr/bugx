#!/usr/bin/env python3
"""把探索计划编译为可执行的 `bugx.case.v1` 用例与 `bugx-ui` journey 契约。

用例是执行器的输入；外加一份 `generated.bugx-ui.md` 供既有 ui_audit 直接消费。
生成过程不读目标源码，只使用计划中已观测到的页面事实。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from core.blackbox.contracts import BlackboxError, SCHEMA_CASE, stable_id, validate_case, validate_plan
from core.blackbox.fsutil import write_json, write_text

MAX_UI_JOURNEYS = 12


def _path_of(url: str) -> str:
    parsed = urlsplit(url)
    path = parsed.path or "/"
    return f"{path}?{parsed.query}" if parsed.query else path


def generate_cases(plan: dict[str, Any], *, out_dir: str | Path) -> list[Path]:
    """按计划中的每个页面生成一条导航用例。"""
    plan = validate_plan(plan)
    directory = Path(out_dir).expanduser().resolve()
    cases_dir = directory / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for index, page in enumerate(plan["pages"], start=1):
        case = {
            "schema_version": SCHEMA_CASE,
            "case_id": stable_id("C", {"plan": plan["plan_id"], "url": page["url"]}),
            "name": f"explore: {page['title']}"[:256],
            "target": {"url": page["url"]},
            "steps": [
                {"id": "step-0001", "action": "goto", "url": page["url"]},
                {"id": "step-0002", "action": "wait_for", "selector": "body", "state": "visible"},
                {"id": "step-0003", "action": "wait", "timeout_s": 1.0},
            ],
            "assertions": [
                {"id": "assert-0001", "kind": "visible", "selector": "body"},
                {"id": "assert-0002", "kind": "title_contains", "expected": page["title"]},
            ],
            "bounds": {"deadline_s": 20, "max_steps": 4, "max_assertions": 4},
        }
        validate_case(case)
        written.append(write_json(cases_dir, f"case-{index:03d}.json", case))
    return written


def export_ui_contract(plan: dict[str, Any], *, out_dir: str | Path) -> Path:
    """把计划导出为单 fence 的 `bugx-ui` 契约，供 `bugx probe ui --journeys` 使用。"""
    plan = validate_plan(plan)
    journeys = []
    for index, page in enumerate(plan["pages"][:MAX_UI_JOURNEYS], start=1):
        title = page["title"]
        journeys.append({
            "id": f"page-{index:03d}",
            "state": "loading",
            "path": _path_of(page["url"]),
            "actions": [],
            "expect": [{"selector": "body", "text": title}],
        })
    spec = {"version": 1, "journeys": journeys}
    body = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True)
    text = (
        "# Generated UI contract (exploration plan)\n\n"
        "由 `bugx blackbox generate` 生成；仅包含导航与页面标题断言。\n\n"
        f"```bugx-ui\n{body}\n```\n"
    )
    return write_text(out_dir, "generated.bugx-ui.md", text)
