#!/usr/bin/env python3
"""黑盒能力统一契约：schema 版本、硬边界与 fail-closed 校验。

所有跨模块工件（探索计划、用例、语义裁决、流量、会话、报告）都必须
先经过本模块校验再落盘或消费。校验只接受精确字段集合，未知字段即拒绝，
避免"多写了字段就默认被信任"的隐式扩张。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

SCHEMA_PLAN = "bugx.exploration-plan.v1"
SCHEMA_CASE = "bugx.case.v1"
SCHEMA_ASSERTION_REQUEST = "bugx.assertion-request.v1"
SCHEMA_VERDICT = "bugx.semantic-verdict.v1"
SCHEMA_TRAFFIC = "bugx.traffic.v1"
SCHEMA_TRAFFIC_REPORT = "bugx.traffic-report.v1"
SCHEMA_SESSION = "bugx.session.v1"
SCHEMA_VALIDATION = "bugx.validation.v1"
SCHEMA_SURFACES = "bugx.test-surfaces.v1"
SCHEMA_REPORT = "bugx.blackbox-report.v1"
SCHEMA_REDTEAM_AUTHORIZATION = "bugx.redteam-authorization.v1"
SCHEMA_REDTEAM_PLAN = "bugx.redteam-plan.v1"
SCHEMA_REDTEAM_REPORT = "bugx.redteam-report.v1"
SCHEMA_REDTEAM_ORACLE = "bugx.redteam-oracle.v1"

# 硬边界：任何调用方都不得通过参数突破。
MAX_PAGES = 10
MAX_DEPTH = 2
MAX_DEADLINE_SECONDS = 60
MAX_STEPS = 40
MAX_ASSERTIONS = 20
MAX_BODY_BYTES = 64 * 1024
MAX_TRAFFIC_RECORDS = 500
MAX_SESSIONS_ENTRIES = 2000
MAX_REPORT_SURFACES = 8
MAX_REDTEAM_CHECKS = 20
MAX_REDTEAM_REQUESTS = 200
MAX_REDTEAM_RPS = 10.0
MAX_REDTEAM_TARGETS = 8
MAX_REDTEAM_PATHS = 16
MAX_REDTEAM_IDENTITIES = 4
MAX_REDTEAM_STATIC_QUERY = 8
REDTEAM_METHODS = frozenset({"GET", "HEAD", "POST"})
REDTEAM_ENVIRONMENTS = frozenset({"local", "staging", "test"})
REDTEAM_CHECK_KINDS = frozenset({"authz_diff", "injection", "oast_ssrf"})
REDTEAM_PAYLOAD_CLASSES = frozenset({
    "sqli_error", "sqli_time", "ssti", "path_traversal", "cmdi_echo",
})
REDTEAM_DEFAULT_CLASSES = frozenset({
    "sqli_error", "sqli_time", "ssti", "path_traversal",
})
REDTEAM_LOCATIONS = frozenset({"query", "form", "json"})
REDTEAM_VERDICTS = frozenset({"CANDIDATE", "NEGATIVE", "BLOCKED", "UNVERIFIED"})
REDTEAM_ORACLE_REF = re.compile(r"^[^#\x00]{1,1024}#[a-z][a-z0-9_-]{0,63}$")
REDTEAM_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
REDTEAM_NONCE = re.compile(r"^[0-9a-f]{32}$")
REDTEAM_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
REDTEAM_PARAM = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
REDTEAM_HEADERS_ENV = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")

SHA256 = re.compile(r"[0-9a-f]{64}")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}")
METHOD = re.compile(r"[A-Z]{3,8}")

CASE_ACTIONS = frozenset({
    "goto", "click", "fill", "press", "select_option", "wait_for",
    "wait", "hover", "screenshot",
})
WAIT_STATES = frozenset({"attached", "detached", "visible", "hidden"})
ASSERTION_KINDS = frozenset({
    "visible", "hidden", "text_contains", "text_equals", "attribute_equals",
    "url_contains", "title_contains", "count_at_least",
})
SEMANTIC_VERDICTS = frozenset({"pass", "fail", "undetermined"})
SURFACES = frozenset({"ui", "api", "security", "a11y", "visual", "performance"})
SURFACE_STATUSES = frozenset({"PASS", "FAIL", "BLOCKED", "UNVERIFIED"})


class BlackboxError(ValueError):
    """黑盒工件或调用参数不满足契约。"""


class BlackboxBlocked(BlackboxError):
    """环境/目标阻塞；调用方必须按 BLOCKED 处理，不得伪装成 PASS。"""


def _fail(where: str, message: str) -> None:
    raise BlackboxError(f"{where}: {message}")


def canonical_json(payload: Any) -> str:
    """稳定序列化：排序键、禁止 NaN、紧凑分隔符。"""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_payload(payload: Any) -> str:
    return sha256_text(canonical_json(payload))


def stable_id(prefix: str, payload: Any) -> str:
    return f"{prefix}-{sha256_payload(payload)[:12]}"


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _object(value: Any, fields: Iterable[str], where: str, *, required: Iterable[str] = ()) -> dict:
    if not isinstance(value, dict):
        _fail(where, "expected an object")
    allowed = set(fields)
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(where, f"unknown fields {unknown}")
    missing = sorted(set(required) - set(value))
    if missing:
        _fail(where, f"missing fields {missing}")
    return value


def _list(value: Any, where: str, *, limit: int, minimum: int = 0) -> list:
    if not isinstance(value, list):
        _fail(where, "expected an array")
    if len(value) > limit:
        _fail(where, f"expected at most {limit} entries")
    if len(value) < minimum:
        _fail(where, f"expected at least {minimum} entries")
    return value


def _text(value: Any, where: str, *, limit: int = 512) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(where, "expected nonempty text")
    if len(value) > limit:
        _fail(where, f"expected text of at most {limit} characters")
    return value


def _optional_text(value: Any, where: str, *, limit: int = 512) -> str | None:
    if value is None:
        return None
    return _text(value, where, limit=limit)


def _int(value: Any, where: str, *, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        _fail(where, f"expected an integer in [{minimum}, {maximum}]")
    return value


def _number(value: Any, where: str, *, minimum: float, maximum: float) -> float:
    if type(value) not in (int, float) or not minimum <= float(value) <= maximum:
        _fail(where, f"expected a number in [{minimum}, {maximum}]")
    return float(value)


def _bool(value: Any, where: str) -> bool:
    if type(value) is not bool:
        _fail(where, "expected a boolean")
    return value


def _sha(value: Any, where: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not SHA256.fullmatch(value):
        _fail(where, "expected a lowercase SHA-256 hex digest")
    return value


def _identifier(value: Any, where: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        _fail(where, "expected an identifier")
    return value


def _http_url(value: Any, where: str) -> str:
    text = _text(value, where, limit=2048)
    try:
        parsed = urlsplit(text)
    except ValueError:
        _fail(where, "expected a valid absolute HTTP(S) URL")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        _fail(where, "expected an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        _fail(where, "URL must not embed credentials")
    return text


def _argv(value: Any, where: str) -> list[str]:
    items = _list(value, where, limit=64, minimum=1)
    for index, item in enumerate(items):
        _text(item, f"{where}[{index}]", limit=1024)
    return list(items)


def validate_plan(plan: Any) -> dict:
    """校验 `bugx.exploration-plan.v1`。"""
    item = _object(
        plan,
        {"schema_version", "plan_id", "target", "bounds", "pages", "steps", "assertions", "provenance"},
        "plan",
        required={"schema_version", "plan_id", "target", "bounds", "pages", "steps", "assertions", "provenance"},
    )
    if item["schema_version"] != SCHEMA_PLAN:
        _fail("plan.schema_version", f"expected {SCHEMA_PLAN}")
    _identifier(item["plan_id"], "plan.plan_id")
    target = _object(item["target"], {"url", "origin"}, "plan.target", required={"url", "origin"})
    _http_url(target["url"], "plan.target.url")
    _http_url(target["origin"], "plan.target.origin")
    bounds = _object(
        item["bounds"], {"max_pages", "max_depth", "deadline_s"}, "plan.bounds",
        required={"max_pages", "max_depth", "deadline_s"},
    )
    _int(bounds["max_pages"], "plan.bounds.max_pages", minimum=1, maximum=MAX_PAGES)
    _int(bounds["max_depth"], "plan.bounds.max_depth", minimum=0, maximum=MAX_DEPTH)
    _number(bounds["deadline_s"], "plan.bounds.deadline_s", minimum=1, maximum=MAX_DEADLINE_SECONDS)
    pages = _list(item["pages"], "plan.pages", limit=MAX_PAGES, minimum=1)
    for index, page in enumerate(pages):
        where = f"plan.pages[{index}]"
        page = _object(page, {"url", "title", "depth", "dom_sha256", "screenshot_sha256"}, where,
                      required={"url", "title", "depth", "dom_sha256"})
        _http_url(page["url"], f"{where}.url")
        _text(page["title"], f"{where}.title", limit=256)
        _int(page["depth"], f"{where}.depth", minimum=0, maximum=MAX_DEPTH)
        _sha(page["dom_sha256"], f"{where}.dom_sha256")
        _sha(page.get("screenshot_sha256"), f"{where}.screenshot_sha256", optional=True)
    steps = _list(item["steps"], "plan.steps", limit=MAX_STEPS, minimum=1)
    for index, step in enumerate(steps):
        where = f"plan.steps[{index}]"
        step = _object(step, {"id", "action", "url", "depth"}, where, required={"id", "action", "url", "depth"})
        _identifier(step["id"], f"{where}.id")
        if step["action"] != "goto":
            _fail(f"{where}.action", "exploration steps are navigation-only")
        _http_url(step["url"], f"{where}.url")
        _int(step["depth"], f"{where}.depth", minimum=0, maximum=MAX_DEPTH)
    assertions = _list(item["assertions"], "plan.assertions", limit=MAX_ASSERTIONS)
    for index, assertion in enumerate(assertions):
        where = f"plan.assertions[{index}]"
        assertion = _object(assertion, {"id", "kind", "path", "expected"}, where,
                            required={"id", "kind", "path", "expected"})
        _identifier(assertion["id"], f"{where}.id")
        if assertion["kind"] not in {"page_loaded", "title_contains"}:
            _fail(f"{where}.kind", "unsupported plan assertion kind")
        _text(assertion["path"], f"{where}.path", limit=2048)
        _text(assertion["expected"], f"{where}.expected", limit=256)
    _object(item["provenance"], {"capability", "created_by", "created_at"}, "plan.provenance",
            required={"capability", "created_by", "created_at"})
    return item


def _fallbacks(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    items = _list(value, where, limit=3)
    for index, item in enumerate(items):
        _text(item, f"{where}[{index}]", limit=512)
    return list(items)


def _case_action(action: Any, where: str) -> dict:
    if not isinstance(action, dict):
        _fail(where, "action must be an object")
    kind = action.get("action")
    if not isinstance(kind, str) or kind not in CASE_ACTIONS:
        _fail(where, f"unsupported action {kind!r}")
    allowed = {"id", "action", "selector", "value", "key", "state", "url", "timeout_s", "fallbacks"}
    item = _object(action, allowed, where, required={"id", "action"})
    _identifier(item["id"], f"{where}.id")
    _fallbacks(item.get("fallbacks"), f"{where}.fallbacks")
    if kind == "goto":
        _http_url(item.get("url"), f"{where}.url")
    if kind in {"click", "fill", "select_option", "hover"}:
        _text(item.get("selector"), f"{where}.selector", limit=512)
    if kind == "fill":
        _text(item.get("value", ""), f"{where}.value", limit=2048)
    if kind == "select_option":
        _text(item.get("value"), f"{where}.value", limit=512)
    if kind == "press":
        _text(item.get("key"), f"{where}.key", limit=48)
    if kind == "wait_for":
        if item.get("state", "visible") not in WAIT_STATES:
            _fail(f"{where}.state", f"expected one of {sorted(WAIT_STATES)}")
        _text(item.get("selector"), f"{where}.selector", limit=512)
    if kind == "wait":
        _number(item.get("timeout_s", 1), f"{where}.timeout_s", minimum=0.05, maximum=10)
    if kind == "screenshot":
        _text(item.get("value"), f"{where}.value", limit=128)
    if "timeout_s" in item and kind != "wait":
        _number(item["timeout_s"], f"{where}.timeout_s", minimum=0.1, maximum=30)
    return item


def _case_assertion(assertion: Any, where: str) -> dict:
    if not isinstance(assertion, dict):
        _fail(where, "assertion must be an object")
    kind = assertion.get("kind")
    if not isinstance(kind, str) or kind not in ASSERTION_KINDS:
        _fail(where, f"unsupported assertion kind {kind!r}")
    item = _object(
        assertion, {"id", "kind", "selector", "expected", "attribute", "value", "count", "fallbacks"},
        where, required={"id", "kind"},
    )
    _identifier(item["id"], f"{where}.id")
    _fallbacks(item.get("fallbacks"), f"{where}.fallbacks")
    if kind in {"visible", "hidden", "text_contains", "text_equals", "attribute_equals", "count_at_least"}:
        _text(item.get("selector"), f"{where}.selector", limit=512)
    if kind == "attribute_equals":
        _text(item.get("attribute"), f"{where}.attribute", limit=64)
        _text(item.get("value"), f"{where}.value", limit=512)
    if kind in {"text_contains", "text_equals", "url_contains", "title_contains"}:
        _text(item.get("expected"), f"{where}.expected", limit=512)
    if kind == "count_at_least":
        _int(item.get("count"), f"{where}.count", minimum=0, maximum=10000)
    return item


def validate_case(case: Any) -> dict:
    """校验 `bugx.case.v1`；UI 用例必须声明 URL 目标。"""
    item = _object(
        case,
        {"schema_version", "case_id", "name", "target", "steps", "assertions", "semantic", "bounds"},
        "case", required={"schema_version", "case_id", "name", "target", "steps", "assertions", "bounds"},
    )
    if item["schema_version"] != SCHEMA_CASE:
        _fail("case.schema_version", f"expected {SCHEMA_CASE}")
    _identifier(item["case_id"], "case.case_id")
    _text(item["name"], "case.name", limit=256)
    target = _object(item["target"], {"url", "argv"}, "case.target")
    if ("url" in target) == ("argv" in target):
        _fail("case.target", "exactly one of url or argv is required")
    if "url" in target:
        _http_url(target["url"], "case.target.url")
    else:
        _argv(target["argv"], "case.target.argv")
    steps = _list(item["steps"], "case.steps", limit=MAX_STEPS, minimum=1)
    for index, step in enumerate(steps):
        _case_action(step, f"case.steps[{index}]")
    assertions = _list(item["assertions"], "case.assertions", limit=MAX_ASSERTIONS)
    for index, assertion in enumerate(assertions):
        _case_assertion(assertion, f"case.assertions[{index}]")
    semantic = _list(item.get("semantic", []), "case.semantic", limit=MAX_ASSERTIONS)
    for index, assertion in enumerate(semantic):
        where = f"case.semantic[{index}]"
        assertion = _object(assertion, {"id", "description", "selector"}, where,
                            required={"id", "description"})
        _identifier(assertion["id"], f"{where}.id")
        _text(assertion["description"], f"{where}.description", limit=1024)
        _optional_text(assertion.get("selector"), f"{where}.selector", limit=512)
    bounds = _object(item["bounds"], {"deadline_s", "max_steps", "max_assertions"}, "case.bounds",
                     required={"deadline_s", "max_steps", "max_assertions"})
    _number(bounds["deadline_s"], "case.bounds.deadline_s", minimum=1, maximum=MAX_DEADLINE_SECONDS)
    _int(bounds["max_steps"], "case.bounds.max_steps", minimum=1, maximum=MAX_STEPS)
    _int(bounds["max_assertions"], "case.bounds.max_assertions", minimum=0, maximum=MAX_ASSERTIONS)
    if len(steps) > bounds["max_steps"]:
        _fail("case.steps", "exceeds bounds.max_steps")
    if len(assertions) + len(semantic) > bounds["max_assertions"]:
        _fail("case.assertions", "exceeds bounds.max_assertions")
    return item


def validate_assertion_request(request: Any) -> dict:
    item = _object(
        request,
        {"schema_version", "request_id", "created_at", "assertion", "evidence", "request_sha256"},
        "request",
        required={"schema_version", "request_id", "created_at", "assertion", "evidence", "request_sha256"},
    )
    if item["schema_version"] != SCHEMA_ASSERTION_REQUEST:
        _fail("request.schema_version", f"expected {SCHEMA_ASSERTION_REQUEST}")
    _text(item["request_id"], "request.request_id", limit=128)
    _text(item["created_at"], "request.created_at", limit=64)
    assertion = _object(item["assertion"], {"id", "description", "selector"}, "request.assertion",
                        required={"id", "description"})
    _identifier(assertion["id"], "request.assertion.id")
    _text(assertion["description"], "request.assertion.description", limit=1024)
    _optional_text(assertion.get("selector"), "request.assertion.selector", limit=512)
    evidence = _object(
        item["evidence"],
        {"screenshot_sha256", "dom_sha256", "screenshot_path", "dom_path"},
        "request.evidence", required={"screenshot_sha256", "dom_sha256", "screenshot_path", "dom_path"},
    )
    _sha(evidence["screenshot_sha256"], "request.evidence.screenshot_sha256")
    _sha(evidence["dom_sha256"], "request.evidence.dom_sha256")
    _text(evidence["screenshot_path"], "request.evidence.screenshot_path", limit=1024)
    _text(evidence["dom_path"], "request.evidence.dom_path", limit=1024)
    expected = request_sha256(item)
    if item["request_sha256"] != expected:
        _fail("request.request_sha256", "digest does not bind the request payload")
    return item


def request_sha256(request: Mapping[str, Any]) -> str:
    payload = {key: value for key, value in request.items() if key != "request_sha256"}
    return sha256_payload(payload)


def validate_verdict(verdict: Any, *, request: Mapping[str, Any] | None = None) -> dict:
    item = _object(
        verdict,
        {"schema_version", "request_id", "request_sha256", "verdict", "reason", "evidence_ref"},
        "verdict",
        required={"schema_version", "request_id", "request_sha256", "verdict", "reason", "evidence_ref"},
    )
    if item["schema_version"] != SCHEMA_VERDICT:
        _fail("verdict.schema_version", f"expected {SCHEMA_VERDICT}")
    _text(item["request_id"], "verdict.request_id", limit=128)
    _sha(item["request_sha256"], "verdict.request_sha256")
    if item["verdict"] not in SEMANTIC_VERDICTS:
        _fail("verdict.verdict", f"expected one of {sorted(SEMANTIC_VERDICTS)}")
    _text(item["reason"], "verdict.reason", limit=2048)
    evidence = _object(
        item["evidence_ref"], {"screenshot_sha256", "dom_sha256"}, "verdict.evidence_ref",
        required={"screenshot_sha256", "dom_sha256"},
    )
    _sha(evidence["screenshot_sha256"], "verdict.evidence_ref.screenshot_sha256")
    _sha(evidence["dom_sha256"], "verdict.evidence_ref.dom_sha256")
    if request is not None:
        if item["request_id"] != request["request_id"]:
            _fail("verdict.request_id", "does not match the assertion request")
        if item["request_sha256"] != request["request_sha256"]:
            _fail("verdict.request_sha256", "does not bind the assertion request")
        expected = request["evidence"]
        if item["evidence_ref"]["screenshot_sha256"] != expected["screenshot_sha256"]:
            _fail("verdict.evidence_ref.screenshot_sha256", "does not match captured evidence")
        if item["evidence_ref"]["dom_sha256"] != expected["dom_sha256"]:
            _fail("verdict.evidence_ref.dom_sha256", "does not match captured evidence")
    return item


def validate_traffic(document: Any) -> dict:
    item = _object(
        document,
        {"schema_version", "session_id", "target", "captured_at", "records"},
        "traffic", required={"schema_version", "session_id", "target", "captured_at", "records"},
    )
    if item["schema_version"] != SCHEMA_TRAFFIC:
        _fail("traffic.schema_version", f"expected {SCHEMA_TRAFFIC}")
    _identifier(item["session_id"], "traffic.session_id")
    _http_url(item["target"], "traffic.target")
    _text(item["captured_at"], "traffic.captured_at", limit=64)
    records = _list(item["records"], "traffic.records", limit=MAX_TRAFFIC_RECORDS)
    for index, record in enumerate(records):
        where = f"traffic.records[{index}]"
        record = _object(
            record,
            {
                "seq", "method", "url", "resource_type", "request_headers", "request_body_sha256",
                "request_body_preview", "status", "response_headers", "response_body_sha256",
                "response_body_preview", "duration_ms",
            },
            where,
            required={
                "seq", "method", "url", "request_headers", "request_body_sha256",
                "status", "response_headers", "response_body_sha256", "duration_ms",
            },
        )
        _int(record["seq"], f"{where}.seq", minimum=0, maximum=10**9)
        if not isinstance(record["method"], str) or not METHOD.fullmatch(record["method"]):
            _fail(f"{where}.method", "expected an uppercase HTTP method")
        _http_url(record["url"], f"{where}.url")
        for key in ("request_headers", "response_headers"):
            headers = record[key]
            if not isinstance(headers, dict) or len(headers) > 64:
                _fail(f"{where}.{key}", "expected at most 64 headers")
            for name, value in headers.items():
                _text(name, f"{where}.{key}.name", limit=128)
                if not isinstance(value, str) or len(value) > 2048:
                    _fail(f"{where}.{key}.{name}", "expected text of at most 2048 characters")
        _sha(record["request_body_sha256"], f"{where}.request_body_sha256")
        _sha(record["response_body_sha256"], f"{where}.response_body_sha256")
        _optional_text(record.get("request_body_preview"), f"{where}.request_body_preview", limit=MAX_BODY_BYTES)
        _optional_text(record.get("response_body_preview"), f"{where}.response_body_preview", limit=MAX_BODY_BYTES)
        if record["status"] is not None:
            _int(record["status"], f"{where}.status", minimum=100, maximum=599)
        _number(record["duration_ms"], f"{where}.duration_ms", minimum=0, maximum=600000)
    return item


def validate_traffic_report(report: Any) -> dict:
    item = _object(
        report,
        {"schema_version", "report_id", "baseline_session", "target", "oracle", "replay", "cases", "summary"},
        "traffic-report",
        required={"schema_version", "report_id", "baseline_session", "target", "oracle", "replay", "cases", "summary"},
    )
    if item["schema_version"] != SCHEMA_TRAFFIC_REPORT:
        _fail("traffic-report.schema_version", f"expected {SCHEMA_TRAFFIC_REPORT}")
    _identifier(item["report_id"], "traffic-report.report_id")
    _identifier(item["baseline_session"], "traffic-report.baseline_session")
    _http_url(item["target"], "traffic-report.target")
    oracle = _object(item["oracle"], {"tier", "provenance"}, "traffic-report.oracle",
                     required={"tier", "provenance"})
    if oracle["tier"] != "invariant" or oracle["provenance"] != "runtime-invariant":
        _fail("traffic-report.oracle", "expected invariant/runtime-invariant")
    replay = _object(item["replay"], {"repeat", "records_total", "records_replayed"}, "traffic-report.replay",
                     required={"repeat", "records_total", "records_replayed"})
    _int(replay["repeat"], "traffic-report.replay.repeat", minimum=1, maximum=5)
    _int(replay["records_total"], "traffic-report.replay.records_total", minimum=0, maximum=MAX_TRAFFIC_RECORDS)
    _int(replay["records_replayed"], "traffic-report.replay.records_replayed", minimum=0, maximum=MAX_TRAFFIC_RECORDS)
    cases = _list(item["cases"], "traffic-report.cases", limit=MAX_TRAFFIC_RECORDS)
    for index, case in enumerate(cases):
        where = f"traffic-report.cases[{index}]"
        case = _object(case, {"seq", "method", "url", "status", "body", "divergence", "stable"}, where,
                       required={"seq", "method", "url", "status", "body", "divergence", "stable"})
        _int(case["seq"], f"{where}.seq", minimum=0, maximum=10**9)
        _text(case["method"], f"{where}.method", limit=16)
        _http_url(case["url"], f"{where}.url")
        for key in ("status", "body"):
            check = _object(case[key], {"expected", "actual", "pass"}, f"{where}.{key}",
                            required={"expected", "actual", "pass"})
            _bool(check["pass"], f"{where}.{key}.pass")
            if key == "status":
                _int(check["expected"], f"{where}.status.expected", minimum=100, maximum=599)
                _int(check["actual"], f"{where}.status.actual", minimum=100, maximum=599)
            else:
                _sha(check["expected"], f"{where}.body.expected")
                _sha(check["actual"], f"{where}.body.actual")
        _list(case["divergence"], f"{where}.divergence", limit=8)
        _bool(case["stable"], f"{where}.stable")
    summary = _object(item["summary"], {"passed", "failed", "blocked", "status"}, "traffic-report.summary",
                      required={"passed", "failed", "blocked", "status"})
    for key in ("passed", "failed", "blocked"):
        _int(summary[key], f"traffic-report.summary.{key}", minimum=0, maximum=MAX_TRAFFIC_RECORDS)
    if summary["status"] not in SURFACE_STATUSES:
        _fail("traffic-report.summary.status", f"expected one of {sorted(SURFACE_STATUSES)}")
    return item


def validate_session_entry(entry: Any, *, seq: int | None = None, prev_sha: str | None = None) -> dict:
    item = _object(
        entry,
        {"schema_version", "seq", "prev_sha", "ts", "step", "observation", "status"},
        "session-entry",
        required={"schema_version", "seq", "prev_sha", "ts", "step", "observation", "status"},
    )
    if item["schema_version"] != SCHEMA_SESSION:
        _fail("session-entry.schema_version", f"expected {SCHEMA_SESSION}")
    _int(item["seq"], "session-entry.seq", minimum=1, maximum=10**9)
    _sha(item["prev_sha"], "session-entry.prev_sha")
    _text(item["ts"], "session-entry.ts", limit=64)
    step = _object(item["step"], {"action", "selector", "value", "url"}, "session-entry.step", required={"action"})
    _text(step["action"], "session-entry.step.action", limit=32)
    observation = _object(
        item["observation"], {"url", "dom_sha256", "screenshot_sha256"}, "session-entry.observation",
        required={"url", "dom_sha256"},
    )
    _http_url(observation["url"], "session-entry.observation.url")
    _sha(observation["dom_sha256"], "session-entry.observation.dom_sha256")
    _sha(observation.get("screenshot_sha256"), "session-entry.observation.screenshot_sha256", optional=True)
    if item["status"] not in {"ok", "failed", "blocked"}:
        _fail("session-entry.status", "expected ok, failed or blocked")
    if seq is not None and item["seq"] != seq:
        _fail("session-entry.seq", f"expected {seq}")
    if prev_sha is not None and item["prev_sha"] != prev_sha:
        _fail("session-entry.prev_sha", "chain does not match the previous entry")
    return item


def session_entry_sha(entry: Mapping[str, Any]) -> str:
    return sha256_payload(entry)


def validate_validation(report: Any) -> dict:
    item = _object(
        report,
        {"schema_version", "validation_id", "case_id", "target", "runs", "verdict", "reason"},
        "validation", required={"schema_version", "validation_id", "case_id", "target", "runs", "verdict", "reason"},
    )
    if item["schema_version"] != SCHEMA_VALIDATION:
        _fail("validation.schema_version", f"expected {SCHEMA_VALIDATION}")
    _identifier(item["validation_id"], "validation.validation_id")
    _identifier(item["case_id"], "validation.case_id")
    _http_url(item["target"], "validation.target")
    runs = _list(item["runs"], "validation.runs", limit=2, minimum=2)
    for index, run in enumerate(runs):
        where = f"validation.runs[{index}]"
        run = _object(run, {"run", "status", "failed_assertions", "url", "dom_sha256"}, where,
                      required={"run", "status", "failed_assertions", "url", "dom_sha256"})
        _int(run["run"], f"{where}.run", minimum=1, maximum=2)
        if run["status"] not in SURFACE_STATUSES:
            _fail(f"{where}.status", f"expected one of {sorted(SURFACE_STATUSES)}")
        failures = _list(run["failed_assertions"], f"{where}.failed_assertions", limit=MAX_ASSERTIONS)
        for failure in failures:
            _identifier(failure, f"{where}.failed_assertions")
        _http_url(run["url"], f"{where}.url")
        _sha(run["dom_sha256"], f"{where}.dom_sha256")
    if item["verdict"] not in {"CONFIRMED_DETERMINISTIC", "FLAKY", "NOT_REPRODUCIBLE", "BLOCKED"}:
        _fail("validation.verdict", "unsupported verdict")
    _text(item["reason"], "validation.reason", limit=2048)
    return item


def validate_report(report: Any) -> dict:
    item = _object(
        report,
        {"schema_version", "report_id", "target", "generated_at", "surfaces", "summary"},
        "report", required={"schema_version", "report_id", "target", "generated_at", "surfaces", "summary"},
    )
    if item["schema_version"] != SCHEMA_REPORT:
        _fail("report.schema_version", f"expected {SCHEMA_REPORT}")
    _identifier(item["report_id"], "report.report_id")
    _http_url(item["target"], "report.target")
    _text(item["generated_at"], "report.generated_at", limit=64)
    surfaces = _list(item["surfaces"], "report.surfaces", limit=MAX_REPORT_SURFACES)
    seen: set[str] = set()
    for index, surface in enumerate(surfaces):
        where = f"report.surfaces[{index}]"
        surface = _object(surface, {"surface", "status", "oracle", "evidence", "findings"}, where,
                          required={"surface", "status", "oracle", "evidence", "findings"})
        if surface["surface"] not in SURFACES:
            _fail(f"{where}.surface", f"expected one of {sorted(SURFACES)}")
        if surface["surface"] in seen:
            _fail(f"{where}.surface", "duplicate surface")
        seen.add(surface["surface"])
        if surface["status"] not in SURFACE_STATUSES:
            _fail(f"{where}.status", f"expected one of {sorted(SURFACE_STATUSES)}")
        oracle = surface["oracle"]
        if oracle is not None:
            oracle = _object(oracle, {"tier", "provenance", "reference"}, f"{where}.oracle",
                             required={"tier", "provenance", "reference"})
            _text(oracle["tier"], f"{where}.oracle.tier", limit=32)
            _text(oracle["provenance"], f"{where}.oracle.provenance", limit=64)
            _text(oracle["reference"], f"{where}.oracle.reference", limit=1024)
        evidence = _list(surface["evidence"], f"{where}.evidence", limit=64)
        for position, ref in enumerate(evidence):
            ref = _object(ref, {"path", "sha256"}, f"{where}.evidence[{position}]", required={"path", "sha256"})
            _text(ref["path"], f"{where}.evidence[{position}].path", limit=1024)
            _sha(ref["sha256"], f"{where}.evidence[{position}].sha256")
        _list(surface["findings"], f"{where}.findings", limit=128)
    summary = _object(item["summary"], {"status", "surfaces_total", "failed", "blocked", "unverified"},
                      "report.summary", required={"status", "surfaces_total", "failed", "blocked", "unverified"})
    if summary["status"] not in SURFACE_STATUSES:
        _fail("report.summary.status", f"expected one of {sorted(SURFACE_STATUSES)}")
    for key in ("surfaces_total", "failed", "blocked", "unverified"):
        _int(summary[key], f"report.summary.{key}", minimum=0, maximum=MAX_REPORT_SURFACES)
    return item


def validate_surfaces(document: Any) -> dict:
    """校验 `bugx.test-surfaces.v1`。"""
    item = _object(
        document,
        {"schema_version", "root", "changed_paths", "surfaces", "summary"},
        "surfaces", required={"schema_version", "root", "changed_paths", "surfaces", "summary"},
    )
    if item["schema_version"] != SCHEMA_SURFACES:
        _fail("surfaces.schema_version", f"expected {SCHEMA_SURFACES}")
    _text(item["root"], "surfaces.root", limit=1024)
    changed = _list(item["changed_paths"], "surfaces.changed_paths", limit=500)
    for index, path in enumerate(changed):
        _text(path, f"surfaces.changed_paths[{index}]", limit=1024)
    surfaces = _list(item["surfaces"], "surfaces.surfaces", limit=MAX_REPORT_SURFACES)
    seen: set[str] = set()
    for index, surface in enumerate(surfaces):
        where = f"surfaces.surfaces[{index}]"
        surface = _object(
            surface, {"surface", "score", "confidence", "reasons", "capabilities", "files"},
            where, required={"surface", "score", "confidence", "reasons", "capabilities", "files"},
        )
        if surface["surface"] not in SURFACES:
            _fail(f"{where}.surface", f"expected one of {sorted(SURFACES)}")
        if surface["surface"] in seen:
            _fail(f"{where}.surface", "duplicate surface")
        seen.add(surface["surface"])
        _number(surface["score"], f"{where}.score", minimum=0, maximum=100)
        if surface["confidence"] not in {"high", "medium", "low"}:
            _fail(f"{where}.confidence", "expected high, medium or low")
        _list(surface["reasons"], f"{where}.reasons", limit=16)
        for position, reason in enumerate(surface["reasons"]):
            _text(reason, f"{where}.reasons[{position}]", limit=512)
        _list(surface["capabilities"], f"{where}.capabilities", limit=16)
        _list(surface["files"], f"{where}.files", limit=64)
    summary = _object(
        item["summary"], {"surfaces_total", "status", "confidence"}, "surfaces.summary",
        required={"surfaces_total", "status", "confidence"},
    )
    _int(summary["surfaces_total"], "surfaces.summary.surfaces_total", minimum=0, maximum=MAX_REPORT_SURFACES)
    if summary["status"] not in SURFACE_STATUSES:
        _fail("surfaces.summary.status", f"expected one of {sorted(SURFACE_STATUSES)}")
    if summary["confidence"] not in {"high", "medium", "low"}:
        _fail("surfaces.summary.confidence", "expected high, medium or low")
    return item


def _redteam_timestamp(value: Any, where: str) -> str:
    text = _text(value, where, limit=64)
    if not REDTEAM_TIMESTAMP.fullmatch(text):
        _fail(where, "expected UTC timestamp YYYY-MM-DDTHH:MM:SSZ")
    try:
        time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        _fail(where, "timestamp is not a valid calendar instant")
    return text


def _redteam_name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not REDTEAM_NAME.fullmatch(value):
        _fail(where, "expected a lowercase identity name (a-z0-9_-)")
    return value


def _redteam_path(value: Any, where: str) -> str:
    text = _text(value, where, limit=2048)
    if not text.startswith("/") or any(ch in text for ch in "?#") or any(ch.isspace() for ch in text):
        _fail(where, "expected an absolute path without query, fragment or whitespace")
    if ".." in text.split("/") or text.startswith("//"):
        _fail(where, "path traversal segments are not allowed")
    return text


def _redteam_origin(value: Any, where: str) -> str:
    text = _http_url(value, where)
    parsed = urlsplit(text)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        _fail(where, "expected a bare origin without path, query or fragment")
    return text


def _redteam_query(value: Any, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > MAX_REDTEAM_STATIC_QUERY:
        _fail(where, f"expected at most {MAX_REDTEAM_STATIC_QUERY} static query fields")
    result: dict[str, str] = {}
    for key, item in value.items():
        _text(key, f"{where}.key", limit=64)
        result[key] = _text(item, f"{where}.{key}", limit=512)
    return result


def validate_redteam_authorization(document: Any) -> dict:
    """校验 `bugx.redteam-authorization.v1`（显式、限期、非破坏性授权）。"""
    item = _object(
        document,
        {
            "schema_version", "authorization_id", "owner", "environment_label",
            "issued_at", "expires_at", "nonce", "acknowledged", "max_requests",
            "rate_per_second", "targets", "identities", "allowed_checks", "callback",
        },
        "redteam-authorization",
        required={
            "schema_version", "authorization_id", "owner", "environment_label",
            "issued_at", "expires_at", "nonce", "acknowledged", "max_requests",
            "rate_per_second", "targets", "identities", "allowed_checks", "callback",
        },
    )
    if item["schema_version"] != SCHEMA_REDTEAM_AUTHORIZATION:
        _fail("redteam-authorization.schema_version", f"expected {SCHEMA_REDTEAM_AUTHORIZATION}")
    _identifier(item["authorization_id"], "redteam-authorization.authorization_id")
    _text(item["owner"], "redteam-authorization.owner", limit=256)
    if item["environment_label"] not in REDTEAM_ENVIRONMENTS:
        _fail(
            "redteam-authorization.environment_label",
            f"expected one of {sorted(REDTEAM_ENVIRONMENTS)}; production is not supported",
        )
    issued = _redteam_timestamp(item["issued_at"], "redteam-authorization.issued_at")
    expires = _redteam_timestamp(item["expires_at"], "redteam-authorization.expires_at")
    if not isinstance(item["nonce"], str) or not REDTEAM_NONCE.fullmatch(item["nonce"]):
        _fail("redteam-authorization.nonce", "expected 32 lowercase hex characters")
    _bool(item["acknowledged"], "redteam-authorization.acknowledged")
    _int(item["max_requests"], "redteam-authorization.max_requests", minimum=1, maximum=MAX_REDTEAM_REQUESTS)
    _number(item["rate_per_second"], "redteam-authorization.rate_per_second",
            minimum=0.5, maximum=MAX_REDTEAM_RPS)

    targets = _list(item["targets"], "redteam-authorization.targets",
                    limit=MAX_REDTEAM_TARGETS, minimum=1)
    seen_origins: set[str] = set()
    for index, target in enumerate(targets):
        where = f"redteam-authorization.targets[{index}]"
        target = _object(target, {"origin", "methods", "path_prefixes"}, where,
                         required={"origin", "methods", "path_prefixes"})
        origin = _redteam_origin(target["origin"], f"{where}.origin")
        if origin in seen_origins:
            _fail(f"{where}.origin", "duplicate target origin")
        seen_origins.add(origin)
        methods = _list(target["methods"], f"{where}.methods", limit=3, minimum=1)
        if (
            any(not isinstance(method, str) for method in methods)
            or len(set(methods)) != len(methods)
            or any(method not in REDTEAM_METHODS for method in methods)
        ):
            _fail(f"{where}.methods", f"expected unique subset of {sorted(REDTEAM_METHODS)}")
        prefixes = _list(target["path_prefixes"], f"{where}.path_prefixes",
                         limit=MAX_REDTEAM_PATHS, minimum=1)
        for position, prefix in enumerate(prefixes):
            _redteam_path(prefix, f"{where}.path_prefixes[{position}]")

    identities = _list(item["identities"], "redteam-authorization.identities",
                       limit=MAX_REDTEAM_IDENTITIES, minimum=1)
    seen_names: set[str] = set()
    for index, identity in enumerate(identities):
        where = f"redteam-authorization.identities[{index}]"
        identity = _object(identity, {"name", "headers_env"}, where, required={"name"})
        name = _redteam_name(identity["name"], f"{where}.name")
        if name in seen_names:
            _fail(f"{where}.name", "duplicate identity name")
        seen_names.add(name)
        if name == "anon":
            if "headers_env" in identity:
                _fail(f"{where}.headers_env", "anonymous identity must not carry credentials")
        else:
            env_name = identity.get("headers_env")
            if not isinstance(env_name, str) or not REDTEAM_HEADERS_ENV.fullmatch(env_name):
                _fail(f"{where}.headers_env", "non-anonymous identity requires an env var reference")

    checks = _list(item["allowed_checks"], "redteam-authorization.allowed_checks",
                   limit=len(REDTEAM_CHECK_KINDS) + len(REDTEAM_PAYLOAD_CLASSES), minimum=1)
    allowed = REDTEAM_CHECK_KINDS | REDTEAM_PAYLOAD_CLASSES
    if (
        any(not isinstance(check, str) for check in checks)
        or len(set(checks)) != len(checks)
        or any(check not in allowed for check in checks)
    ):
        _fail("redteam-authorization.allowed_checks", f"expected unique subset of {sorted(allowed)}")

    callback = _object(item["callback"], {"mode", "base_url", "hits_path"},
                       "redteam-authorization.callback", required={"mode"})
    if callback["mode"] not in {"local", "url"}:
        _fail("redteam-authorization.callback.mode", "expected local or url")
    if callback["mode"] == "local":
        if "base_url" in callback or "hits_path" in callback:
            _fail("redteam-authorization.callback", "local mode must not declare base_url or hits_path")
    else:
        _redteam_origin(callback.get("base_url"), "redteam-authorization.callback.base_url")
        hits_path = _text(callback.get("hits_path"), "redteam-authorization.callback.hits_path", limit=1024)
        if ".." in hits_path.split("/"):
            _fail("redteam-authorization.callback.hits_path", "path traversal segments are not allowed")
    return item


def validate_redteam_plan(plan: Any) -> dict:
    """校验 `bugx.redteam-plan.v1`；破坏性载荷类别不在可表达集合内。"""
    item = _object(plan, {"schema_version", "plan_id", "target", "checks"}, "redteam-plan",
                   required={"schema_version", "plan_id", "target", "checks"})
    if item["schema_version"] != SCHEMA_REDTEAM_PLAN:
        _fail("redteam-plan.schema_version", f"expected {SCHEMA_REDTEAM_PLAN}")
    _identifier(item["plan_id"], "redteam-plan.plan_id")
    _http_url(item["target"], "redteam-plan.target")
    checks = _list(item["checks"], "redteam-plan.checks", limit=MAX_REDTEAM_CHECKS, minimum=1)
    seen: set[str] = set()
    for index, check in enumerate(checks):
        where = f"redteam-plan.checks[{index}]"
        check = _object(
            check,
            {"id", "kind", "method", "path", "query", "expect", "param", "location",
             "identity", "classes", "wait_s"},
            where, required={"id", "kind", "method", "path"},
        )
        identifier = _identifier(check["id"], f"{where}.id")
        if identifier in seen:
            _fail(f"{where}.id", "duplicate check id")
        seen.add(identifier)
        kind = check["kind"]
        if kind not in REDTEAM_CHECK_KINDS:
            _fail(f"{where}.kind", f"expected one of {sorted(REDTEAM_CHECK_KINDS)}")
        method = check["method"]
        if method not in REDTEAM_METHODS:
            _fail(f"{where}.method", f"expected one of {sorted(REDTEAM_METHODS)}")
        _redteam_path(check["path"], f"{where}.path")
        if "query" in check:
            _redteam_query(check["query"], f"{where}.query")
        if kind == "authz_diff":
            for forbidden in ("param", "location", "identity", "classes", "wait_s"):
                if forbidden in check:
                    _fail(f"{where}.{forbidden}", "not allowed for authz_diff")
            expect = check.get("expect")
            if not isinstance(expect, dict) or not 2 <= len(expect) <= MAX_REDTEAM_IDENTITIES:
                _fail(f"{where}.expect", "expected 2..4 identity expectations")
            outcomes = []
            for name, outcome in expect.items():
                _redteam_name(name, f"{where}.expect.name")
                if outcome not in {"allow", "deny"}:
                    _fail(f"{where}.expect.{name}", "expected allow or deny")
                outcomes.append(outcome)
            if "allow" not in outcomes or "deny" not in outcomes:
                _fail(f"{where}.expect", "requires at least one allow and one deny")
        elif kind == "injection":
            for forbidden in ("expect", "wait_s"):
                if forbidden in check:
                    _fail(f"{where}.{forbidden}", "not allowed for injection")
            if not isinstance(check.get("param"), str) or not REDTEAM_PARAM.fullmatch(check["param"]):
                _fail(f"{where}.param", "expected a parameter name")
            location = check.get("location")
            if location not in REDTEAM_LOCATIONS:
                _fail(f"{where}.location", f"expected one of {sorted(REDTEAM_LOCATIONS)}")
            if location != "query" and method != "POST":
                _fail(f"{where}.location", "form/json payloads require POST")
            _redteam_name(check.get("identity"), f"{where}.identity")
            classes = _list(check.get("classes"), f"{where}.classes", limit=4, minimum=1)
            if (
                any(not isinstance(cls, str) for cls in classes)
                or len(set(classes)) != len(classes)
                or any(cls not in REDTEAM_PAYLOAD_CLASSES for cls in classes)
            ):
                _fail(f"{where}.classes", f"expected unique subset of {sorted(REDTEAM_PAYLOAD_CLASSES)}")
        else:  # oast_ssrf
            for forbidden in ("expect", "classes"):
                if forbidden in check:
                    _fail(f"{where}.{forbidden}", "not allowed for oast_ssrf")
            if not isinstance(check.get("param"), str) or not REDTEAM_PARAM.fullmatch(check["param"]):
                _fail(f"{where}.param", "expected a parameter name")
            location = check.get("location")
            if location not in REDTEAM_LOCATIONS:
                _fail(f"{where}.location", f"expected one of {sorted(REDTEAM_LOCATIONS)}")
            if location != "query" and method != "POST":
                _fail(f"{where}.location", "form/json payloads require POST")
            _redteam_name(check.get("identity"), f"{where}.identity")
            _number(check.get("wait_s"), f"{where}.wait_s", minimum=1, maximum=10)
    return item


def _redteam_observation(observation: Any, where: str) -> dict:
    item = _object(
        observation,
        {"seq", "identity", "method", "url", "payload_class", "payload_sha256",
         "request_headers", "request_body_sha256", "status", "response_body_sha256",
         "response_preview", "duration_ms", "signal"},
        where,
        required={"seq", "identity", "method", "url", "payload_class", "payload_sha256",
                  "request_headers", "request_body_sha256", "status",
                  "response_body_sha256", "duration_ms", "signal"},
    )
    _int(item["seq"], f"{where}.seq", minimum=0, maximum=10**9)
    _redteam_name(item["identity"], f"{where}.identity")
    if item["method"] not in REDTEAM_METHODS:
        _fail(f"{where}.method", f"expected one of {sorted(REDTEAM_METHODS)}")
    _http_url(item["url"], f"{where}.url")
    if item["payload_class"] not in REDTEAM_PAYLOAD_CLASSES | {"authz", "oast"}:
        _fail(f"{where}.payload_class", "unsupported payload class")
    _sha(item["payload_sha256"], f"{where}.payload_sha256")
    _sha(item["request_body_sha256"], f"{where}.request_body_sha256")
    _sha(item["response_body_sha256"], f"{where}.response_body_sha256")
    headers = item["request_headers"]
    if not isinstance(headers, dict) or len(headers) > 32:
        _fail(f"{where}.request_headers", "expected at most 32 headers")
    for name, value in headers.items():
        _text(name, f"{where}.request_headers.name", limit=128)
        if not isinstance(value, str) or len(value) > 2048:
            _fail(f"{where}.request_headers.{name}", "expected text of at most 2048 characters")
    _int(item["status"], f"{where}.status", minimum=0, maximum=599)
    _optional_text(item.get("response_preview"), f"{where}.response_preview", limit=4096)
    _number(item["duration_ms"], f"{where}.duration_ms", minimum=0, maximum=600000)
    _text(item["signal"], f"{where}.signal", limit=128)
    return item


def _redteam_finding(finding: Any, where: str) -> dict:
    item = _object(
        finding,
        {"fingerprint", "title", "severity", "cwe", "root_cause", "evidence_paths",
         "poc_cmd", "poc_input", "poc_negative_input"},
        where,
        required={"fingerprint", "title", "severity", "cwe", "root_cause",
                  "evidence_paths", "poc_cmd", "poc_input", "poc_negative_input"},
    )
    _text(item["fingerprint"], f"{where}.fingerprint", limit=256)
    _text(item["title"], f"{where}.title", limit=512)
    if item["severity"] not in {"low", "medium", "high", "critical"}:
        _fail(f"{where}.severity", "unsupported severity")
    _text(item["cwe"], f"{where}.cwe", limit=32)
    _text(item["root_cause"], f"{where}.root_cause", limit=2048)
    paths = _list(item["evidence_paths"], f"{where}.evidence_paths", limit=8, minimum=1)
    for index, path in enumerate(paths):
        _text(path, f"{where}.evidence_paths[{index}]", limit=1024)
    _text(item["poc_cmd"], f"{where}.poc_cmd", limit=4096)
    _text(item["poc_input"], f"{where}.poc_input", limit=4096)
    _text(item["poc_negative_input"], f"{where}.poc_negative_input", limit=4096)
    return item


def validate_redteam_report(report: Any) -> dict:
    """校验 `bugx.redteam-report.v1`；红队只产候选，不写 confirmed。"""
    item = _object(
        report,
        {"schema_version", "report_id", "mode", "target", "authorization_sha256",
         "plan_sha256", "engine", "started_at", "finished_at", "requests_sent",
         "checks", "summary"},
        "redteam-report",
        required={"schema_version", "report_id", "mode", "target", "authorization_sha256",
                  "plan_sha256", "engine", "started_at", "finished_at", "requests_sent",
                  "checks", "summary"},
    )
    if item["schema_version"] != SCHEMA_REDTEAM_REPORT:
        _fail("redteam-report.schema_version", f"expected {SCHEMA_REDTEAM_REPORT}")
    _identifier(item["report_id"], "redteam-report.report_id")
    if item["mode"] not in {"dry_run", "execute"}:
        _fail("redteam-report.mode", "expected dry_run or execute")
    _http_url(item["target"], "redteam-report.target")
    _sha(item["authorization_sha256"], "redteam-report.authorization_sha256")
    _sha(item["plan_sha256"], "redteam-report.plan_sha256")
    engine = _object(item["engine"], {"version", "build_id"}, "redteam-report.engine",
                     required={"version", "build_id"})
    _text(engine["version"], "redteam-report.engine.version", limit=64)
    _int(engine["build_id"], "redteam-report.engine.build_id", minimum=0, maximum=10**9)
    _redteam_timestamp(item["started_at"], "redteam-report.started_at")
    _redteam_timestamp(item["finished_at"], "redteam-report.finished_at")
    _int(item["requests_sent"], "redteam-report.requests_sent", minimum=0, maximum=MAX_REDTEAM_REQUESTS)
    checks = _list(item["checks"], "redteam-report.checks", limit=MAX_REDTEAM_CHECKS, minimum=1)
    for index, check in enumerate(checks):
        where = f"redteam-report.checks[{index}]"
        check = _object(check, {"id", "kind", "verdict", "reason", "oracle", "observations", "finding"},
                        where, required={"id", "kind", "verdict", "reason", "oracle", "observations"})
        _identifier(check["id"], f"{where}.id")
        if check["kind"] not in REDTEAM_CHECK_KINDS:
            _fail(f"{where}.kind", f"expected one of {sorted(REDTEAM_CHECK_KINDS)}")
        if check["verdict"] not in REDTEAM_VERDICTS:
            _fail(f"{where}.verdict", f"expected one of {sorted(REDTEAM_VERDICTS)}")
        _text(check["reason"], f"{where}.reason", limit=2048)
        oracle = _object(check["oracle"], {"tier", "provenance", "reference"}, f"{where}.oracle",
                         required={"tier", "provenance", "reference"})
        if oracle["tier"] != "invariant" or oracle["provenance"] != "runtime-invariant":
            _fail(f"{where}.oracle", "expected invariant/runtime-invariant")
        if not isinstance(oracle["reference"], str) or not REDTEAM_ORACLE_REF.fullmatch(oracle["reference"]):
            _fail(f"{where}.oracle.reference", "expected <real artifact path>#<check-id>")
        observations = _list(check["observations"], f"{where}.observations", limit=64)
        for position, observation in enumerate(observations):
            _redteam_observation(observation, f"{where}.observations[{position}]")
        if "finding" in check:
            _redteam_finding(check["finding"], f"{where}.finding")
    summary = _object(item["summary"], {"candidates", "negative", "blocked", "unverified", "status"},
                      "redteam-report.summary",
                      required={"candidates", "negative", "blocked", "unverified", "status"})
    for key in ("candidates", "negative", "blocked", "unverified"):
        _int(summary[key], f"redteam-report.summary.{key}", minimum=0, maximum=MAX_REDTEAM_CHECKS)
    if summary["status"] not in SURFACE_STATUSES:
        _fail("redteam-report.summary.status", f"expected one of {sorted(SURFACE_STATUSES)}")
    return item


def validate_redteam_oracle(document: Any) -> dict:
    """校验 `bugx.redteam-oracle.v1`：独立 oracle 文件，供 finding 确认门引用。"""
    item = _object(document, {"schema_version", "report_id", "report_sha256", "checks"},
                   "redteam-oracle",
                   required={"schema_version", "report_id", "report_sha256", "checks"})
    if item["schema_version"] != SCHEMA_REDTEAM_ORACLE:
        _fail("redteam-oracle.schema_version", f"expected {SCHEMA_REDTEAM_ORACLE}")
    _identifier(item["report_id"], "redteam-oracle.report_id")
    _sha(item["report_sha256"], "redteam-oracle.report_sha256")
    checks = _list(item["checks"], "redteam-oracle.checks", limit=MAX_REDTEAM_CHECKS, minimum=1)
    for index, check in enumerate(checks):
        where = f"redteam-oracle.checks[{index}]"
        check = _object(check, {"id", "kind", "expected", "observed"}, where,
                        required={"id", "kind", "expected", "observed"})
        _identifier(check["id"], f"{where}.id")
        if check["kind"] not in REDTEAM_CHECK_KINDS:
            _fail(f"{where}.kind", f"expected one of {sorted(REDTEAM_CHECK_KINDS)}")
        _text(check["expected"], f"{where}.expected", limit=2048)
        _text(check["observed"], f"{where}.observed", limit=2048)
    return item
