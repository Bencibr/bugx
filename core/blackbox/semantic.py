#!/usr/bin/env python3
"""语义断言两阶段协议：核心只取证，宿主只裁决。

阶段一 `prepare`：把不可机械判定的断言与截图/DOM 绑定成请求，计算
request_sha256。阶段二 `ingest`：只接受绑定同一请求与同一证据哈希的
裁决；缺失、伪造或 `undetermined` 一律保留 `UNVERIFIED`，绝不升级为 PASS。

语义裁决 provenance 恒为 `agent-generated`：只能产生候选 Finding，
不能单独通过 finding_confirmation 的独立 oracle 硬门。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from core.blackbox.contracts import (
    BlackboxError,
    SCHEMA_ASSERTION_REQUEST,
    SCHEMA_VERDICT,
    request_sha256,
    stable_id,
    utc_now,
    validate_assertion_request,
    validate_verdict,
)
from core.blackbox.fsutil import read_json, read_text, write_json

REQUESTS_SCHEMA = "bugx.assertion-requests.v1"
REPORT_SCHEMA = "bugx.semantic-report.v1"
VERDICTS_SCHEMA = "bugx.semantic-verdicts.v1"


def _file_sha(directory: Path, name: str) -> str:
    path = directory / name
    if not path.is_file():
        raise BlackboxError(f"semantic evidence is missing: {name}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(case: dict[str, Any], case_run: dict[str, Any], *, out_dir: str | Path) -> dict[str, Any]:
    """为用例中的语义断言生成宿主裁决请求。"""
    directory = Path(out_dir).expanduser().resolve()
    evidence = case_run.get("evidence") or {}
    screenshot = evidence.get("screenshot_path")
    dom_path = evidence.get("dom_path")
    if not screenshot or not evidence.get("screenshot_sha256"):
        raise BlackboxError("semantic assertions require a captured screenshot")
    if _file_sha(directory, screenshot) != evidence["screenshot_sha256"]:
        raise BlackboxError("screenshot digest changed on disk")
    if _file_sha(directory, dom_path) != evidence["dom_sha256"]:
        raise BlackboxError("DOM digest changed on disk")

    requests = []
    for assertion in case.get("semantic", []):
        payload = {
            "schema_version": SCHEMA_ASSERTION_REQUEST,
            "request_id": stable_id("R", {"case": case["case_id"], "assertion": assertion["id"]}),
            "created_at": utc_now(),
            "assertion": {
                "id": assertion["id"],
                "description": assertion["description"],
                **({"selector": assertion["selector"]} if assertion.get("selector") else {}),
            },
            "evidence": {
                "screenshot_sha256": evidence["screenshot_sha256"],
                "dom_sha256": evidence["dom_sha256"],
                "screenshot_path": screenshot,
                "dom_path": dom_path,
            },
        }
        payload["request_sha256"] = request_sha256(payload)
        validate_assertion_request(payload)
        requests.append(payload)

    document = {"schema_version": REQUESTS_SCHEMA, "case_id": case["case_id"], "requests": requests}
    write_json(directory, "assertion-requests.json", document)
    return document


def ingest(*, out_dir: str | Path, verdicts_path: str | Path) -> dict[str, Any]:
    """校验宿主裁决并生成语义报告。"""
    directory = Path(out_dir).expanduser().resolve()
    requests_doc = read_json(directory / "assertion-requests.json")
    if requests_doc.get("schema_version") != REQUESTS_SCHEMA:
        raise BlackboxError("assertion-requests.json has an unsupported schema")
    requests = [validate_assertion_request(item) for item in requests_doc.get("requests", [])]
    if not requests:
        raise BlackboxError("no semantic assertion requests were prepared")

    verdicts_doc = read_json(verdicts_path)
    if not isinstance(verdicts_doc, dict) or verdicts_doc.get("schema_version") != VERDICTS_SCHEMA:
        raise BlackboxError(f"verdict file must use schema {VERDICTS_SCHEMA}")
    raw_verdicts = verdicts_doc.get("verdicts")
    if not isinstance(raw_verdicts, list):
        raise BlackboxError("verdicts must be an array")

    by_id: dict[str, dict[str, Any]] = {}
    for raw in raw_verdicts:
        verdict = validate_verdict(raw)
        if verdict["request_id"] in by_id:
            raise BlackboxError(f"duplicate verdict for {verdict['request_id']}")
        by_id[verdict["request_id"]] = verdict

    known = {item["request_id"] for item in requests}
    extra = sorted(set(by_id) - known)
    if extra:
        raise BlackboxError(f"verdicts reference unknown requests: {extra}")

    entries = []
    counts = {"pass": 0, "fail": 0, "undetermined": 0, "missing": 0}
    for request in requests:
        verdict = by_id.get(request["request_id"])
        if verdict is None:
            counts["missing"] += 1
            entries.append({
                "id": request["assertion"]["id"], "request_id": request["request_id"],
                "verdict": "missing", "status": "UNVERIFIED", "reason": "host verdict missing",
            })
            continue
        validate_verdict(verdict, request=request)
        if _file_sha(directory, request["evidence"]["screenshot_path"]) != request["evidence"]["screenshot_sha256"]:
            raise BlackboxError("screenshot digest changed before verdict ingestion")
        if _file_sha(directory, request["evidence"]["dom_path"]) != request["evidence"]["dom_sha256"]:
            raise BlackboxError("DOM digest changed before verdict ingestion")
        outcome = verdict["verdict"]
        counts[outcome] += 1
        entries.append({
            "id": request["assertion"]["id"],
            "request_id": request["request_id"],
            "verdict": outcome,
            "status": {"pass": "PASS", "fail": "FAIL", "undetermined": "UNVERIFIED"}[outcome],
            "reason": verdict["reason"],
            "provenance": "agent-generated",
            "candidate_only": outcome == "fail",
        })

    status = "UNVERIFIED"
    if counts["fail"]:
        status = "FAIL"
    elif counts["pass"] == len(requests):
        status = "PASS"
    report = {
        "schema_version": REPORT_SCHEMA,
        "case_id": requests_doc.get("case_id"),
        "entries": entries,
        "summary": {**counts, "status": status},
    }
    write_json(directory, "semantic-report.json", report)
    return report


def verdict_template(directory: str | Path) -> str:
    """生成宿主可回填的裁决模板（不包含任何裁决结论）。"""
    document = read_json(Path(directory).expanduser().resolve() / "assertion-requests.json")
    lines = [f'{{"schema_version": "{VERDICTS_SCHEMA}", "verdicts": [']
    rows = []
    for request in document["requests"]:
        rows.append(json.dumps({
            "schema_version": SCHEMA_VERDICT,
            "request_id": request["request_id"],
            "request_sha256": request["request_sha256"],
            "verdict": "<pass|fail|undetermined>",
            "reason": "<evidence-based reason>",
            "evidence_ref": {
                "screenshot_sha256": request["evidence"]["screenshot_sha256"],
                "dom_sha256": request["evidence"]["dom_sha256"],
            },
        }, ensure_ascii=False, indent=2))
    lines.append(",\n".join(rows))
    lines.append("]}")
    return "\n".join(lines)
