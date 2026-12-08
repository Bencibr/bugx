#!/usr/bin/env python3
"""变更影响 → 黑盒测试面选择。

输入：git 变更路径 + 行为图（路由/事件/数据库/配置/权限/并发）。
输出：`bugx.test-surfaces.v1` 的确定性排序，供 Worker claim 与测试策略消费。
空 diff 时回退到行为图并标记低置信，不假装"没有测试面"。
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from core.autonomous_cve.behavior_graph import build_behavior_graph
from core.blackbox.contracts import SCHEMA_SURFACES, validate_surfaces
from core.blackbox.fsutil import write_json
from core.planning.domain_router import DomainSpecializedRouter

FORM_SURFACES: dict[str, tuple[str, ...]] = {
    "web": ("ui", "api", "a11y"),
    "mobile_android": ("ui", "a11y"),
    "mobile_ios": ("ui", "a11y"),
    "miniprogram": ("ui", "api"),
    "binary": ("performance",),
    "backend": ("api",),
}
GRAPH_SURFACES: dict[str, tuple[str, ...]] = {
    "http-route": ("api",),
    "event": ("api",),
    "database": ("api",),
    "config": ("security",),
    "permission": ("security",),
    "external-service": ("api",),
    "concurrency": ("performance",),
}


def _git_changed(root: Path, base: str) -> list[str]:
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "diff", "--name-only", base],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()][:500]


def select_surfaces(
    root: str | Path,
    *,
    changed: Iterable[str] | None = None,
    base: str = "HEAD",
    out_dir: str | Path | None = None,
    include_graph: bool = True,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成测试面排序；确定性、无 LLM、失败降级为低置信。"""
    project_root = Path(root).expanduser().resolve()
    changed_paths = list(changed) if changed is not None else _git_changed(project_root, base)
    scores: Counter[str] = Counter()
    reasons: dict[str, list[str]] = {}
    files: dict[str, list[str]] = {}
    caps: dict[str, list[str]] = {}

    profile = dict(profile or {})

    for path in changed_paths:
        form, probes = DomainSpecializedRouter.resolve_target_form_and_probes(path, profile)
        for surface in FORM_SURFACES.get(form, ("api",)):
            scores[surface] += 10
            reasons.setdefault(surface, []).append(f"changed:{path} -> {form}")
            files.setdefault(surface, []).append(path)
        for probe in probes:
            for surface in FORM_SURFACES.get(form, ("api",)):
                caps.setdefault(surface, []).append(probe)

    graph_used = False
    if include_graph:
        try:
            graph = build_behavior_graph(project_root)
            graph_used = True
            counts: Counter[str] = Counter()
            for surface in graph.get("surfaces", []):
                kind = str(surface.get("kind") or "")
                for target in GRAPH_SURFACES.get(kind, ()):
                    counts[target] += 1
            for surface, count in counts.items():
                scores[surface] += min(30, count)
                reasons.setdefault(surface, []).append(f"behavior-graph:{surface}={count}")
        except Exception as exc:  # 行为图失败不阻断选面，但降置信
            reasons.setdefault("_warnings", []).append(f"behavior graph unavailable: {exc}")

    if not scores:
        doc = {
            "schema_version": SCHEMA_SURFACES,
            "root": str(project_root),
            "changed_paths": changed_paths,
            "surfaces": [],
            "summary": {"surfaces_total": 0, "status": "UNVERIFIED", "confidence": "low"},
        }
        validate_surfaces(doc)
        if out_dir is not None:
            write_json(out_dir, "test-surfaces.json", doc)
        return doc

    ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:8]
    surfaces = []
    for name, score in ordered:
        confidence = "high" if changed_paths and score >= 20 else ("medium" if score >= 10 else "low")
        extras = {"ui": {"ui_probe"}, "a11y": {"ui_probe"}, "api": {"postmcp"}}.get(name, set())
        unique_caps = sorted(set(caps.get(name, [])) | extras)
        surfaces.append({
            "surface": name,
            "score": min(100, score),
            "confidence": confidence,
            "reasons": reasons.get(name, [])[:16],
            "capabilities": unique_caps[:16],
            "files": sorted(set(files.get(name, [])))[:64],
        })
    overall = "high" if changed_paths and graph_used else ("medium" if changed_paths or graph_used else "low")
    doc = {
        "schema_version": SCHEMA_SURFACES,
        "root": str(project_root),
        "changed_paths": changed_paths,
        "surfaces": surfaces,
        "summary": {
            "surfaces_total": len(surfaces),
            "status": "UNVERIFIED" if overall == "low" else "PASS",
            "confidence": overall,
        },
    }
    validate_surfaces(doc)
    if out_dir is not None:
        write_json(out_dir, "test-surfaces.json", doc)
    return doc
