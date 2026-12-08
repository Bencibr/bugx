#!/usr/bin/env python3
"""OASIS SARIF 2.1.0 统一构建原语、CWE 归一化与 ``codeFlows`` 序列化器（SSOT）。

DOC-022：消除 ``finding_report.to_sarif`` 与 ``sast_probe.export_to_sarif`` 两套
各自拼接 SARIF 信封的重复逻辑，并统一补齐：
1. 严格 ``CWE-<digits>`` 编号归一化与 ``external/cwe/cwe-*`` 标准 tags；
2. 多步骤 / 跨文件 / 跨服务证据的 OASIS ``codeFlows[].threadFlows[]`` 序列化；
3. 1-based 行列号（``startLine >= 1`` / ``startColumn >= 1``）与 POSIX 路径约束。

本模块仅依赖 Python 标准库，可被报告层与探针层安全共享而不引入重型依赖环。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"

_CWE_RE = re.compile(r"\bCWE-(\d+)\b", re.IGNORECASE)
_DIGITS_ONLY_RE = re.compile(r"^\d+$")
_SEVERITY_TO_LEVEL = {
    "critical": "error",
    "high": "error",
    "medium": "warning",
    "low": "note",
    "info": "note",
}
_SEVERITY_SCORE = {
    "critical": "9.5",
    "high": "8.0",
    "medium": "5.0",
    "low": "2.0",
    "info": "1.0",
}


def normalize_cwe(raw: object) -> str:
    """从任意原始 CWE 文本提取规范 ``CWE-<digits>``；无法识别返回空字符串。"""
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple)):
        for item in raw:
            norm = normalize_cwe(item)
            if norm:
                return norm
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    match = _CWE_RE.search(text)
    if match:
        return f"CWE-{int(match.group(1))}"
    if _DIGITS_ONLY_RE.match(text):
        return f"CWE-{int(text)}"
    return ""


def sarif_level(severity: object) -> str:
    """将 BugX 严重度映射为 SARIF 2.1.0 level（error/warning/note）。"""
    return _SEVERITY_TO_LEVEL.get(str(severity or "medium").strip().lower(), "warning")


def security_severity_score(severity: object) -> str:
    """将 BugX 严重度映射为 GitHub Code Scanning 兼容的 0-10 分值字符串。"""
    return _SEVERITY_SCORE.get(str(severity or "medium").strip().lower(), "5.0")


def normalize_uri(path: object) -> str:
    """规范化 SARIF artifactLocation.uri 为相对 POSIX 风格路径。"""
    raw = str(path or "").strip().replace("\\", "/")
    while raw.startswith("./"):
        raw = raw[2:]
    return raw


def build_physical_location(
    path: object,
    *,
    line: object = None,
    col: object = None,
    snippet: object = None,
) -> dict[str, Any]:
    """构建符合 SARIF 2.1.0 1-based 行列契约的 physicalLocation 对象。"""
    phys: dict[str, Any] = {
        "artifactLocation": {"uri": normalize_uri(path)},
    }
    region: dict[str, Any] = {}
    if isinstance(line, int) and not isinstance(line, bool) and line >= 1:
        region["startLine"] = line
    if isinstance(col, int) and not isinstance(col, bool) and col >= 1:
        region["startColumn"] = col
    snippet_text = str(snippet or "").strip() if snippet is not None else ""
    if snippet_text:
        region["snippet"] = {"text": snippet_text}
    if region:
        phys["region"] = region
    return phys


def build_code_flows(
    steps: Sequence[Mapping[str, Any]],
    *,
    thread_id: str = "flow-1",
    min_steps: int = 2,
) -> list[dict[str, Any]]:
    """将有序证据/数据流步骤编码为 OASIS SARIF 2.1.0 ``codeFlows``。

    步骤不足 ``min_steps`` 或不含有效路径时返回空列表（调用方不挂载 ``codeFlows``）。
    """
    valid_steps = [
        step for step in steps
        if isinstance(step, Mapping) and normalize_uri(step.get("path") or step.get("file"))
    ]
    if len(valid_steps) < max(1, min_steps):
        return []

    thread_locations: list[dict[str, Any]] = []
    for order, step in enumerate(valid_steps, 1):
        path_val = step.get("path") or step.get("file")
        line_val = step.get("line")
        raw_col = step.get("col")
        col_val = (
            raw_col if isinstance(raw_col, int) and not isinstance(raw_col, bool) and raw_col >= 1
            else None
        )
        snippet_val = step.get("snippet") or step.get("evidence")
        phys = build_physical_location(
            path_val, line=line_val, col=col_val, snippet=snippet_val,
        )
        location_obj: dict[str, Any] = {"physicalLocation": phys}
        msg_text = str(step.get("message") or step.get("note") or step.get("symbol") or "").strip()
        if msg_text:
            location_obj["message"] = {"text": msg_text}

        nesting = step.get("nesting_level", 0)
        if not isinstance(nesting, int) or isinstance(nesting, bool) or nesting < 0:
            nesting = 0
        tfl: dict[str, Any] = {
            "location": location_obj,
            "nestingLevel": nesting,
            "executionOrder": order,
        }
        kind_val = step.get("kinds") or step.get("kind") or step.get("role")
        if isinstance(kind_val, (list, tuple)):
            kinds = [str(k).strip() for k in kind_val if str(k).strip()]
            if kinds:
                tfl["kinds"] = kinds
        elif isinstance(kind_val, str) and kind_val.strip():
            tfl["kinds"] = [kind_val.strip()]
        thread_locations.append(tfl)

    return [{"threadFlows": [{"id": thread_id, "locations": thread_locations}]}]


def build_rule_entry(
    rule_id: str,
    *,
    name: str = "",
    short_description: str = "",
    full_description: str = "",
    help_text: str = "",
    cwe: object = "",
    category: str = "",
    severity: object = "",
    extra_tags: Sequence[str] = (),
) -> dict[str, Any]:
    """构建规范化的 SARIF ``tool.driver.rules[]`` 条目。"""
    norm_cwe = normalize_cwe(cwe) or normalize_cwe(rule_id)
    tags: list[str] = ["security"]
    if norm_cwe:
        tags.append(f"external/cwe/{norm_cwe.lower()}")
    for tag in extra_tags:
        clean = str(tag).strip()
        if clean and clean not in tags:
            tags.append(clean)

    props: dict[str, Any] = {
        "cwe": norm_cwe or "CWE-Unknown",
        "tags": tags,
    }
    if category:
        props["category"] = str(category)
    if severity:
        props["security-severity"] = security_severity_score(severity)

    entry: dict[str, Any] = {
        "id": rule_id,
        "name": name or rule_id,
        "shortDescription": {"text": short_description or name or rule_id},
        "properties": props,
    }
    if full_description:
        entry["fullDescription"] = {"text": full_description}
    if help_text:
        entry["help"] = {"text": help_text}
    return entry


def build_sarif_document(
    *,
    tool_name: str,
    rules: Sequence[dict[str, Any]],
    results: Sequence[dict[str, Any]],
    tool_version: str = "",
    information_uri: str = "https://bugx.dev",
    invocations: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """组装顶层 OASIS SARIF 2.1.0 文档信封。"""
    driver: dict[str, Any] = {
        "name": tool_name,
        "informationUri": information_uri,
        "rules": list(rules),
    }
    if tool_version:
        driver["semanticVersion"] = tool_version
    run_obj: dict[str, Any] = {
        "tool": {"driver": driver},
        "results": list(results),
    }
    if invocations is not None:
        run_obj["invocations"] = list(invocations)
    return {
        "$schema": SARIF_SCHEMA,
        "version": SARIF_VERSION,
        "runs": [run_obj],
    }
