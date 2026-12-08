#!/usr/bin/env python3
"""`bugx blackbox` 命令行入口（宿主、Worker 复合工具与脚本化验收共用）。

所有写操作都要求显式 `--out`，不隐式污染项目目录；退出码约定：
0 通过 / 1 发现失败 / 2 参数或契约错误 / 3 阻塞或未验证。
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # 允许 `python core/blackbox/cli.py ...` 直接执行
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import argparse
import json
from typing import Any

from core.blackbox.case_dsl import load_case
from core.blackbox.contracts import BlackboxBlocked, BlackboxError
from core.blackbox.generate import export_ui_contract, generate_cases
from core.blackbox.plan import explore
from core.blackbox.redteam import run_redteam
from core.blackbox.report import build_report
from core.blackbox.runner import run_case
from core.blackbox.semantic import ingest, prepare
from core.blackbox.session import load as load_session
from core.blackbox.traffic import capture, replay
from core.blackbox.validate import validate_reproduction
from core.planning.surface_selector import select_surfaces


def _print(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _exit_status(status: str) -> int:
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 3, "UNVERIFIED": 3}.get(status, 3)


def _cmd_explore(args: argparse.Namespace) -> int:
    plan = explore(
        args.url,
        out_dir=args.out,
        max_pages=args.max_pages,
        max_depth=args.max_depth,
        deadline_s=args.deadline,
        observe_s=args.observe,
    )
    _print(plan, as_json=args.json)
    return 0


def _cmd_generate(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).expanduser().read_text(encoding="utf-8"))
    cases = generate_cases(plan, out_dir=args.out)
    contract = export_ui_contract(plan, out_dir=args.out)
    _print({"cases": [str(path) for path in cases], "ui_contract": str(contract)}, as_json=args.json)
    return 0


def _cmd_case_run(args: argparse.Namespace) -> int:
    case = load_case(args.case)
    report = run_case(case, out_dir=args.out, timeout_ms=int(args.timeout * 1000))
    _print(report, as_json=args.json)
    return _exit_status(report["status"])


def _cmd_assert_prepare(args: argparse.Namespace) -> int:
    case = load_case(args.case)
    report = run_case(case, out_dir=args.out, timeout_ms=int(args.timeout * 1000))
    if report["status"] == "BLOCKED":
        _print(report, as_json=args.json)
        return 3
    document = prepare(case, report, out_dir=args.out)
    _print(document, as_json=args.json)
    return 0


def _cmd_assert_ingest(args: argparse.Namespace) -> int:
    report = ingest(out_dir=args.out, verdicts_path=args.verdicts)
    _print(report, as_json=args.json)
    return _exit_status(report["summary"]["status"])


def _cmd_traffic_capture(args: argparse.Namespace) -> int:
    document = capture(
        args.url, out_dir=args.out, max_records=args.max_records, deadline_s=args.deadline,
        observe_s=args.observe,
    )
    _print(document, as_json=args.json)
    return 0


def _cmd_traffic_replay(args: argparse.Namespace) -> int:
    report = replay(
        args.traffic, out_dir=args.out, repeat=args.repeat, allow_mutating=args.allow_mutating,
    )
    _print(report, as_json=args.json)
    return _exit_status(report["summary"]["status"])


def _cmd_surfaces(args: argparse.Namespace) -> int:
    changed = [item for item in (args.changed or "").split(",") if item] or None
    document = select_surfaces(
        args.root, changed=changed, base=args.base, out_dir=args.out,
    )
    _print(document, as_json=args.json)
    return 0 if document["summary"]["status"] == "PASS" else 3


def _cmd_redteam(args: argparse.Namespace) -> int:
    report = run_redteam(
        args.plan,
        authorization_path=args.authorization,
        out_dir=args.out,
        execute=args.execute,
        acknowledged=args.acknowledged,
        deadline_s=args.deadline,
        project_root=Path.cwd(),
    )
    _print(report, as_json=args.json)
    if report["mode"] == "dry_run":
        return 0
    return _exit_status(report["summary"]["status"])


def _cmd_validate(args: argparse.Namespace) -> int:
    case = load_case(args.case)
    report = validate_reproduction(case, out_dir=args.out, timeout_ms=int(args.timeout * 1000))
    _print(report, as_json=args.json)
    return {
        "CONFIRMED_DETERMINISTIC": 0,
        "NOT_REPRODUCIBLE": 1,
        "FLAKY": 1,
        "BLOCKED": 3,
    }[report["verdict"]]


def _artifact_item(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    schema = payload.get("schema_version")
    if schema == "bugx.case-run.v1":
        return {"surface": "ui", "status": payload.get("status", "UNVERIFIED"),
                "evidence_paths": [path], "findings": []}
    if schema == "bugx.semantic-report.v1":
        return {"surface": "ui", "status": payload.get("summary", {}).get("status", "UNVERIFIED"),
                "evidence_paths": [path], "findings": []}
    if schema == "bugx.traffic-report.v1":
        oracle = dict(payload.get("oracle") or {})
        oracle["reference"] = f"traffic:{payload.get('report_id')}"
        return {"surface": "api", "status": payload.get("summary", {}).get("status", "UNVERIFIED"),
                "oracle": oracle, "evidence_paths": [path],
                "findings": [case for case in payload.get("cases", []) if case.get("divergence")]}
    if schema == "bugx.validation.v1":
        status = {"CONFIRMED_DETERMINISTIC": "FAIL", "NOT_REPRODUCIBLE": "PASS",
                  "FLAKY": "UNVERIFIED", "BLOCKED": "BLOCKED"}[payload.get("verdict", "BLOCKED")]
        return {"surface": "ui", "status": status, "evidence_paths": [path], "findings": []}
    if schema == "bugx.redteam-report.v1":
        checks = payload.get("checks") or []
        oracle = checks[0].get("oracle") if checks else None
        findings = [check["finding"] for check in checks if check.get("finding")]
        return {
            "surface": "security",
            "status": payload.get("summary", {}).get("status", "UNVERIFIED"),
            "oracle": oracle,
            "evidence_paths": [path],
            "findings": findings,
        }
    return None


def _cmd_report(args: argparse.Namespace) -> int:
    items = []
    for raw in args.input:
        path = Path(raw).expanduser().resolve()
        item = _artifact_item(path)
        if item is None:
            raise BlackboxError(f"unsupported report artifact: {path}")
        items.append(item)
    report = build_report(args.target, items=items, out_dir=args.out)
    _print(report, as_json=args.json)
    return _exit_status(report["summary"]["status"])


def _cmd_session(args: argparse.Namespace) -> int:
    _print(load_session(args.out), as_json=args.json)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bugx blackbox", description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--out", type=Path, required=True, help="受限 artifact 输出目录")
        p.add_argument("--json", action="store_true", help="输出完整 JSON")

    p = sub.add_parser("explore", help="有界同源探索并生成计划")
    p.add_argument("--url", required=True)
    p.add_argument("--max-pages", type=int, default=10)
    p.add_argument("--max-depth", type=int, default=2)
    p.add_argument("--deadline", type=float, default=45.0, help="总截止秒数（≤60）")
    p.add_argument("--observe", type=float, default=0.8, help="每页最小观测秒数（0-5）")
    common(p)
    p.set_defaults(handler=_cmd_explore)

    p = sub.add_parser("generate", help="把探索计划编译为用例与 bugx-ui 契约")
    p.add_argument("--plan", required=True)
    common(p)
    p.set_defaults(handler=_cmd_generate)

    p = sub.add_parser("case-run", help="执行一条 bugx.case.v1 用例")
    p.add_argument("--case", required=True)
    p.add_argument("--timeout", type=float, default=10.0)
    common(p)
    p.set_defaults(handler=_cmd_case_run)

    p = sub.add_parser("assert-prepare", help="执行用例并生成语义裁决请求")
    p.add_argument("--case", required=True)
    p.add_argument("--timeout", type=float, default=10.0)
    common(p)
    p.set_defaults(handler=_cmd_assert_prepare)

    p = sub.add_parser("assert-ingest", help="校验宿主裁决并生成语义报告")
    p.add_argument("--verdicts", required=True)
    common(p)
    p.set_defaults(handler=_cmd_assert_ingest)

    p = sub.add_parser("traffic-capture", help="录制页面加载期 HTTP 流量")
    p.add_argument("--url", required=True)
    p.add_argument("--max-records", type=int, default=200)
    p.add_argument("--deadline", type=float, default=45.0)
    p.add_argument("--observe", type=float, default=2.0, help="加载后最小观测秒数（0.5-5）")
    common(p)
    p.set_defaults(handler=_cmd_traffic_capture)

    p = sub.add_parser("traffic-replay", help="回放流量并与基线比较")
    p.add_argument("--traffic", required=True)
    p.add_argument("--repeat", type=int, default=2)
    p.add_argument("--allow-mutating", action="store_true")
    common(p)
    p.set_defaults(handler=_cmd_traffic_replay)

    p = sub.add_parser("surfaces", help="按变更与行为图选择测试面")
    p.add_argument("--root", type=Path, default=Path.cwd())
    p.add_argument("--changed", help="逗号分隔的变更路径；省略则读 git diff")
    p.add_argument("--base", default="HEAD")
    common(p)
    p.set_defaults(handler=_cmd_surfaces)

    p = sub.add_parser("redteam", help="授权红队主动验证（默认 dry-run，--execute 才发包）")
    p.add_argument("--plan", required=True, help="bugx.redteam-plan.v1 计划")
    p.add_argument("--authorization", required=True, help="bugx.redteam-authorization.v1 授权")
    p.add_argument("--execute", action="store_true", help="真正发送请求；缺省只做 dry-run")
    p.add_argument("--acknowledged", action="store_true", help="确认已获得目标书面授权")
    p.add_argument("--deadline", type=float, default=60.0, help="总截止秒数（≤60）")
    common(p)
    p.set_defaults(handler=_cmd_redteam)

    p = sub.add_parser("validate", help="同一用例独立双跑校验")
    p.add_argument("--case", required=True)
    p.add_argument("--timeout", type=float, default=10.0)
    common(p)
    p.set_defaults(handler=_cmd_validate)

    p = sub.add_parser("report", help="聚合已有产物为多面报告")
    p.add_argument("--target", required=True)
    p.add_argument("--input", action="append", required=True, help="artifact JSON，可重复")
    common(p)
    p.set_defaults(handler=_cmd_report)

    p = sub.add_parser("session-show", help="校验并展示会话日志有效前缀")
    common(p)
    p.set_defaults(handler=_cmd_session)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except BlackboxBlocked as exc:
        print(f"[bugx blackbox] BLOCKED: {exc}", file=sys.stderr)
        return 3
    except BlackboxError as exc:
        print(f"[bugx blackbox] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
