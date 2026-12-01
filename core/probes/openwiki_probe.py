#!/usr/bin/env python3
"""OpenWiki 探针：探测目标仓库的 wiki 叙述层可用性与新鲜度（DOC-032）。

定位（DOC-032 §接入设计）：OpenWiki 是第五层知识——AST 事实 / 关系图 /
语义索引 / 错题经验之上的"项目叙述层"，供勘察与假设生成参考。它是 LLM
归纳的**待验证假设**，不是符号级事实，也永不进入 Finding 证据链；缺失
不构成降级（状态 ABSENT = 维持现状，附安装建议）。

本探针永远 exit 0（纯建议性，不阻断、不交互），与 efficiency_probe 的
DEGRADED-决策流不同：OpenWiki 的"回退"就是不使用它，无需用户决策。
"""

from __future__ import annotations
# --- 引擎导入根（直接执行脚本时自举 core.* 命名空间）---
import sys as _sys
from pathlib import Path as _Path

for _p in _Path(__file__).resolve().parents:
    if (_p / "core" / "bugx.md").is_file():
        if str(_p) not in _sys.path:
            _sys.path.insert(0, str(_p))
        break
del _p

import argparse
import json
import shutil
import sys
from pathlib import Path

from core.supervisor.worker_execution import WorkerExecutionError, run_bounded

WIKI_DIR = "openwiki"
META_DIR = ".openwiki"
# 实测（A/B 0.6.83）：OpenWiki 把元数据写在 openwiki/ 目录内而非项目根
# .openwiki/；页面按 architecture/components/concepts/operations 子目录
# 分布，不存在根级 index.md。
MANIFEST = "openwiki/.page-manifest.json"
LAST_UPDATE = "openwiki/.last-update.json"
INSTALL_HINT = "npm install -g openwiki && openwiki --init（需 Node.js ≥ 22；模型经 OPENWIKI_PROVIDER 配置，或以 MCP 模式复用宿主 agent）"


def _git_last_commit_time(root: Path) -> tuple[int | None, dict[str, object]]:
    try:
        result = run_bounded(
            ["git", "log", "-1", "--format=%ct"],
            cwd=root,
            timeout=10.0,
        )
    except (OSError, WorkerExecutionError) as exc:
        attached_cleanup = getattr(exc, "cleanup", None)
        return None, dict(attached_cleanup) if isinstance(attached_cleanup, dict) else {}
    cleanup = dict(getattr(result, "cleanup", {}) or {})
    if (
        result.returncode != 0
        or getattr(result, "timed_out", False)
        or getattr(result, "output_exceeded", False)
        or cleanup.get("recovery_required")
    ):
        return None, cleanup
    try:
        return int((result.stdout or "").strip()), cleanup
    except ValueError:
        return None, cleanup


def _wiki_freshness(
    root: Path,
    wiki_time: int | None,
    status: str,
) -> tuple[str, str, dict[str, object]]:
    """返回 (freshness, note, process_cleanup)。"""
    if status == "interrupted":
        return "interrupted", "上次生成未完成（status=interrupted），建议重跑 openwiki --init/--update", {}
    if wiki_time is None:
        return "unknown", "无法读取 wiki 更新时间", {}
    head_time, cleanup = _git_last_commit_time(root)
    if head_time is None:
        return "unknown", "仓库无 git 历史可比对", cleanup
    if wiki_time >= head_time:
        return "fresh", "wiki 晚于最近一次提交", cleanup
    return "stale", "wiki 落后于最近一次提交（建议 openwiki --update）", cleanup


def inspect(root: Path) -> dict:
    root = root.resolve()
    manifest_path = root / MANIFEST
    last_update_path = root / LAST_UPDATE

    cli_path = shutil.which("openwiki")
    cli_version = ""
    cleanups: list[dict[str, object]] = []
    if cli_path:
        try:
            result = run_bounded([cli_path, "--version"], cwd=root, timeout=10.0)
            cleanup = dict(getattr(result, "cleanup", {}) or {})
            if cleanup:
                cleanups.append(cleanup)
            if (
                not getattr(result, "timed_out", False)
                and not getattr(result, "output_exceeded", False)
                and not cleanup.get("recovery_required")
            ):
                cli_version = (result.stdout or result.stderr or "").strip()[:80]
        except (OSError, WorkerExecutionError) as exc:
            cli_version = ""
            attached_cleanup = getattr(exc, "cleanup", None)
            if isinstance(attached_cleanup, dict) and attached_cleanup:
                cleanups.append(dict(attached_cleanup))

    wiki_dir = root / WIKI_DIR
    wiki_present = wiki_dir.is_dir() and not wiki_dir.is_symlink() and any(
        path.is_file() and not path.is_symlink() and path.suffix == ".md"
        for path in wiki_dir.rglob("*.md"))
    pages = 0
    claims = 0
    last_update = ""
    generation_status = ""
    wiki_time: int | None = None
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                manifest_pages = manifest.get("pages")
                if isinstance(manifest_pages, dict):
                    pages = len(manifest_pages)
        except (OSError, ValueError):
            pass
    if last_update_path.is_file() and not last_update_path.is_symlink():
        try:
            update_info = json.loads(last_update_path.read_text(encoding="utf-8"))
            if isinstance(update_info, dict):
                last_update = str(update_info.get("updatedAt") or "")
                generation_status = str(update_info.get("status") or "")
                updated_at = update_info.get("updatedAt")
                if isinstance(updated_at, str) and updated_at.endswith("Z"):
                    from datetime import datetime
                    try:
                        wiki_time = int(datetime.fromisoformat(
                            updated_at.replace("Z", "+00:00")).timestamp())
                    except ValueError:
                        wiki_time = None
        except (OSError, ValueError):
            pass
    claims_dir = wiki_dir / ".claims"
    if claims_dir.is_dir():
        claims = sum(1 for f in claims_dir.rglob("*.json") if f.is_file())

    status = "ABSENT"
    freshness, note = "none", "尚未生成 wiki"
    if wiki_present:
        freshness, note, wiki_cleanup = _wiki_freshness(root, wiki_time, generation_status)
        if wiki_cleanup:
            cleanups.append(wiki_cleanup)
        status = "READY" if freshness in {"fresh", "unknown"} else "STALE"
    if not cli_path and not wiki_present:
        status = "ABSENT"

    recovery_required = any(bool(item.get("recovery_required")) for item in cleanups)
    residual_processes = [
        process
        for item in cleanups
        for process in (item.get("residual_processes") or [])
        if isinstance(process, dict)
    ]
    residual_groups = sorted({
        int(group)
        for item in cleanups
        for group in (item.get("residual_process_groups") or [])
        if isinstance(group, int)
    })
    cleanup_errors = [
        str(error)
        for item in cleanups
        for error in (item.get("errors") or [])
    ]
    if recovery_required:
        status = "RECOVERY_REQUIRED"
        note = f"{note}；子进程清理存在残余，需要恢复"

    recommendations = []
    if status == "ABSENT":
        recommendations.append(
            "未使用叙述层 wiki（可选增强，DOC-032）；不影响审计，如需自建见 "
            "docs/DOC-032_OPENWIKI_NARRATIVE_LAYER_PLAN.md")
    elif status == "STALE":
        if freshness == "interrupted":
            recommendations.append(
                "上次生成未完成（status=interrupted）：重跑 openwiki --init 或 "
                "openwiki --update 补齐 wiki 后再进入勘察")
        else:
            recommendations.append("wiki 落后于代码：运行 openwiki --update 刷新后再进入勘察")
    else:
        recommendations.append("wiki 可作为勘察参考与假设来源；其断言仍须以 "
                              "symbol_index/project_graph 事实核验后方可作为 Finding 依据")
    if recovery_required:
        recommendations.insert(
            0,
            "子进程清理存在残余：请按 cleanup.residual_processes / residual_process_groups "
            "恢复后再信任本次探针",
        )

    cleanup_status = (
        "recovery_required" if recovery_required
        else ("observed_clean" if cleanups else "not_observed")
    )
    return {
        "probe": "openwiki",
        "status": status,
        "freshness": freshness,
        "note": note,
        "cli": {"found": bool(cli_path), "version": cli_version},
        "wiki": {
            "present": wiki_present, "pages": pages, "claims": claims,
            "last_update": last_update,
        },
        "recommendations": recommendations,
        "cleanup_status": cleanup_status,
        "recovery_required": recovery_required,
        "cleanup": {
            "status": cleanup_status,
            "recovery_required": recovery_required,
            "commands": cleanups,
            "residual_processes": residual_processes,
            "residual_process_groups": residual_groups,
            "errors": cleanup_errors,
            "unobserved_escape_possible": True,
            "controller_crash_cleanup": "not_guaranteed",
        },
    }


def is_available() -> tuple[bool, str]:
    """降级契约：机械探测叙述层能力前置条件（<5ms，零阻塞、零子进程）。

    只查 openwiki CLI 是否在 PATH（不执行 --version 子进程）；缺失时
    detail 明确给出安装建议。纯建议性能力：缺失不阻断审计（ABSENT=维持现状）。
    """
    cli_path = shutil.which("openwiki")
    if cli_path:
        return True, f"openwiki CLI 可用: {cli_path}"
    return False, f"openwiki CLI 未安装：叙述层能力缺失（{INSTALL_HINT}）；缺失不构成降级阻断，回退就是不使用 wiki"


def run_static_degraded(root: Path | str | None = None) -> dict:
    """降级路径：CLI 缺失时仅静态读取 wiki 产物（清单/更新时间/页面目录）。

    降级契约：输出与成功路径（inspect，status=READY）**可区分**——
    status="degraded" + degraded=True + degraded_reason；findings 恒为空
    （叙述层是待验证假设，按 DOC-032 永不进入 Finding 证据链）。
    """
    root_path = Path(root or Path.cwd()).resolve()
    available, availability_detail = is_available()
    wiki_dir = root_path / WIKI_DIR
    wiki_present = wiki_dir.is_dir() and any(wiki_dir.rglob("*.md"))
    manifest_path = root_path / MANIFEST
    pages = 0
    if manifest_path.is_file() and not manifest_path.is_symlink():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict) and isinstance(manifest.get("pages"), dict):
                pages = len(manifest["pages"])
        except (OSError, ValueError) as exc:
            notes = [f"manifest 读取失败（显式留痕，不静默）: {exc.__class__.__name__}: {exc}"]
        else:
            notes = []
    else:
        notes = []
    return {
        "probe": "openwiki",
        "status": "degraded",
        "degraded": True,
        "degraded_reason": (
            "openwiki_cli_unavailable" if not available else "static_mode_forced"
        ),
        "success": True,
        "root": str(root_path),
        "findings": [],
        "evidence": {
            "wiki_present": wiki_present,
            "manifest_pages": pages,
            "availability_detail": availability_detail,
            "narrative_layer_note": "叙述层内容属待验证假设，禁止作为 Finding 依据",
        },
        "notes": notes or [
            "降级模式：仅静态读取 wiki 产物；不执行 CLI 子进程，不刷新 wiki",
        ],
        "recommendations": [] if available else [f"如需叙述层增强：{INSTALL_HINT}"],
        "checks_not_run": ["openwiki-version", "freshness-git-compare"],
    }


def print_report(report: dict, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    status = report["status"]
    print(f"[openwiki] {status}（{report['freshness']}）")
    wiki = report["wiki"]
    if report["status"] == "READY":
        print(f"  wiki 就绪：{wiki['pages']} 页 / {wiki['claims']} 条溯源声明，"
              f"最后更新 {wiki['last_update'] or '未知'}")
    for item in report["recommendations"]:
        print(f"  → {item}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check",), nargs="?", default="check")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--static-degraded", action="store_true",
        help="显式执行降级路径（仅静态读取 wiki 产物；输出 status=degraded，"
             "findings 恒为空）",
    )
    args = parser.parse_args(argv)
    if args.static_degraded:
        print(json.dumps(
            run_static_degraded(args.root), ensure_ascii=False, indent=2,
        ))
        return 0
    report = inspect(args.root.resolve())
    print_report(report, getattr(args, "json", False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
