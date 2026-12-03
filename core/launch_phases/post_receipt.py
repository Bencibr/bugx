#!/usr/bin/env python3
"""launch_phases/post_receipt.py - 标准化验收凭证收据生成与权威核验 (DOC-154)."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from core.launch_phases.common import (
    AGENT_DIR,
    resolve_project_root,
    uses_project_layout,
    bugx_paths,
)
from core.launch_phases.git_state import (
    capture_git_state,
    split_runtime_state_paths,
    worktree_digest,
)
from core.launch_phases.session_runtime import (
    append_runtime_event,
    baseline_json,
)
from core.coverage.coverage_forensics import coverage_debt_units
from core.ledger.receipt_contract import (
    verify_receipt_coverage_contract,
    verify_receipt_terminal_contract,
)

ACCEPTANCE_ARTIFACT_KEYS = (
    "module-coverage.md",
    "audit-supervisor.json",
    "bugx-runtime.json",
    "bugx-life.json",
    "report.md",
    "findings.json",
)
_PROJECT_ARTIFACT_ALIASES = {
    "audit-supervisor.json": "supervisor.json",
    "bugx-runtime.json": "runtime.json",
    "bugx-life.json": "life.json",
}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_COMPLETE_OUTCOMES = frozenset({"COMPLETE", "COMPLETE_WITH_FINDINGS"})
_INCOMPLETE_OUTCOMES = frozenset({"INCOMPLETE", "BLOCKED"})


class ReceiptArtifactError(ValueError):
    """验收工件缺失、越界或不满足规范哈希契约。"""


def acceptance_artifact_candidates(key: str, *, project_layout: bool) -> tuple[str, ...]:
    if key not in ACCEPTANCE_ARTIFACT_KEYS:
        raise ReceiptArtifactError(f"未知验收工件键: {key}")
    alias = _PROJECT_ARTIFACT_ALIASES.get(key)
    if alias and project_layout:
        return (alias, key)
    return (key,)


def validate_acceptance_artifact_hashes(hashes: Any) -> dict[str, str]:
    if not isinstance(hashes, dict):
        raise ReceiptArtifactError("artifact_hashes 必须是对象")
    unknown = sorted(set(hashes) - set(ACCEPTANCE_ARTIFACT_KEYS))
    missing = [key for key in ACCEPTANCE_ARTIFACT_KEYS if key not in hashes]
    if unknown or missing:
        raise ReceiptArtifactError(
            f"验收收据必须且只能绑定六个规范工件；未知={unknown} 缺失={missing}"
        )
    normalized: dict[str, str] = {}
    for key in ACCEPTANCE_ARTIFACT_KEYS:
        digest = hashes[key]
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ReceiptArtifactError(f"工件 {key} 必须声明 64 位小写 SHA-256")
        normalized[key] = digest
    return normalized


def _read_regular_file(path: Path, *, limit: int = _MAX_ARTIFACT_BYTES) -> bytes:
    from core import secure_atomic

    return secure_atomic.read_regular_file(path, limit=limit)


def read_acceptance_artifact(path: Path) -> bytes:
    """Read one artifact without following final or parent symlinks."""
    return _read_regular_file(path)


def hash_acceptance_artifact(path: Path) -> str:
    return hashlib.sha256(read_acceptance_artifact(path)).hexdigest()


def resolve_acceptance_artifact(
    receipt_path: Path,
    data: Mapping[str, Any],
    key: str,
) -> Path:
    """Resolve exactly one canonical artifact and reject alias conflicts."""
    project_layout = data.get("artifact_layout") == "project"
    if data.get("artifact_layout") not in (None, "project", "canonical"):
        raise ReceiptArtifactError("artifact_layout 必须是 project 或 canonical")
    located: list[Path] = []
    seen: set[Path] = set()
    for directory in resolve_receipt_artifact_dirs(receipt_path, dict(data)):
        for candidate in acceptance_artifact_candidates(key, project_layout=project_layout):
            path = directory / candidate
            if path in seen:
                continue
            seen.add(path)
            if path.is_symlink():
                raise ReceiptArtifactError(f"验收工件不得为符号链接: {path}")
            if path.is_file():
                located.append(path)
    if not located:
        raise ReceiptArtifactError(f"验收工件缺失: {key}")
    if len(located) > 1:
        raise ReceiptArtifactError(f"验收工件别名冲突: {key} -> {located}")
    return located[0]


def validate_receipt_outcome(data: Mapping[str, Any]) -> None:
    outcome = str(data.get("outcome") or "").strip().upper()
    if outcome not in _COMPLETE_OUTCOMES | _INCOMPLETE_OUTCOMES:
        raise ReceiptArtifactError(f"不支持的验收终态: {outcome!r}")
    expected = outcome in _INCOMPLETE_OUTCOMES
    if data.get("allow_incomplete") is not expected:
        raise ReceiptArtifactError(
            f"终态 {outcome} 的 allow_incomplete 必须显式为 {str(expected).lower()}"
        )


def _pp():
    return sys.modules.get("core.launch_phases.post_phase") or sys.modules.get("launch_phases.post_phase")


def _get_pp_attr(name: str, fallback=None):
    pp = _pp()
    if pp and hasattr(pp, name):
        return getattr(pp, name)
    return fallback


def _verify_receipt_before_publish(staged_path: Path) -> None:
    verification = verify_acceptance_receipt(staged_path)
    if not verification.get("verified"):
        raise ValueError(f"验收收据暂存自检失败: {verification.get('reason')}")


def build_source_binding(runtime: dict, root: Path, end_state: dict) -> dict[str, Any]:
    """Build the DOC-013 source binding block for an acceptance receipt."""
    start = runtime.get("startup_git_state")
    start = start if isinstance(start, dict) else {}
    start_scan = str(start.get("scan") or "unavailable")
    start_capture = start_scan
    if start_scan == "ok":
        start_capture = "resumed" if start.get("resumed") else "ok"
    start_head = str(start.get("head")) if start.get("head") else None
    start_dirty_raw = start.get("dirty_paths") if start_scan == "ok" else None
    end_scan = str(end_state.get("scan") or "error")
    end_dirty_raw = end_state.get("dirty_paths") if end_scan == "ok" else None
    start_source, _start_runtime = split_runtime_state_paths(root, start_dirty_raw)
    end_source, runtime_state = split_runtime_state_paths(root, end_dirty_raw)
    evidence_names = set(ACCEPTANCE_ARTIFACT_KEYS) | {
        "acceptance-evidence-receipt.json",
    }

    def _split_evidence(paths: list[str]) -> tuple[list[str], list[str]]:
        source: list[str] = []
        evidence: list[str] = []
        for rel in paths:
            (evidence if Path(rel).name in evidence_names else source).append(rel)
        return source, evidence

    start_source, start_evidence = _split_evidence(start_source)
    end_source, end_evidence = _split_evidence(end_source)
    runtime_state = sorted(set(runtime_state) | set(start_evidence) | set(end_evidence))
    if start_dirty_raw is None or end_dirty_raw is None:
        new_dirty: list[str] | None = None
    else:
        new_dirty = sorted(set(end_source) - set(start_source))
    digest: str | None = None
    digest_status = "ok"
    if new_dirty:
        digest, digest_status = worktree_digest(root, new_dirty)
    head_end = end_state.get("head") or None
    if start_head and head_end:
        head_drift = "none" if start_head == head_end else "advanced"
    else:
        head_drift = "unknown"
    if not head_end:
        status = "unknown"
    elif end_scan != "ok" or start_capture not in {"ok", "resumed"}:
        status = "partial"
    elif new_dirty:
        status = "dirty_declared"
    else:
        status = "bound"
    return {
        "schema": 1,
        "kind": "acceptance",
        "repo_root": end_state.get("repo_root") or start.get("repo_root"),
        "head_start": start_head,
        "start_capture": start_capture,
        "dirty_start": start_source if start_dirty_raw is not None else None,
        "dirty_end": end_source if end_dirty_raw is not None else None,
        "new_dirty_paths": new_dirty,
        "runtime_state_paths": runtime_state,
        "dirty_scan_end": end_scan,
        "head_drift": head_drift,
        "commit_policy": runtime.get("commit_policy"),
        "commit_status": runtime.get("commit_status"),
        "worktree_digest": digest,
        "worktree_digest_status": digest_status,
        "status": status,
    }


def write_acceptance_receipt(runtime: dict, outcome: str) -> Path | None:
    """原子固化标准化验收凭证收据 (DOC-154 / AGENTS.md 第 6 完成门)。"""
    try:
        import core.secure_atomic as secure_atomic

        root_fn = _get_pp_attr("resolve_project_root", resolve_project_root)
        root = root_fn()
        uses_layout_fn = _get_pp_attr("uses_project_layout", uses_project_layout)
        state_dir: Path | None = None
        if uses_layout_fn():
            try:
                state_dir = bugx_paths.require(root).state_root
            except Exception:
                state_dir = None
        if state_dir is None:
            # 无项目布局时收据属于**项目运行态**，与 ``_path_values_for_root``
            # 同源：落在项目根，绝不回退到 AGENT_DIR（可执行引擎目录）。
            # 旧实现回退 AGENT_DIR 后，``state_dir.parent`` 是引擎目录的父级，
            # 镜像写盘会把收据复制到源码树里（实测出现
            # ``core/acceptance-evidence-receipt.json``），而自检按项目根找不到
            # 工件，报「工件缺失: audit-supervisor.json」。
            state_dir = root

        state_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = state_dir / "acceptance-evidence-receipt.json"

        # Git state (DOC-013): read-only end snapshot for source binding.
        git_state = capture_git_state(root)
        commit_hash = git_state.get("head") or "unknown"

        # Engine Version
        engine_version = "unknown"
        try:
            ver_file = Path(__file__).resolve().parent.parent / "metadata.txt"
            if ver_file.is_file():
                version: str | None = None
                build_id: str | None = None
                for line in ver_file.read_text(encoding="utf-8").splitlines():
                    if version is None and (
                        line.startswith("bugx_version:") or line.startswith("version:")
                    ):
                        version = line.split(":", 1)[1].strip().strip('"').strip("'")
                    elif build_id is None and line.startswith("build_id:"):
                        build_id = line.split(":", 1)[1].strip().strip('"').strip("'")
                if version:
                    engine_version = (
                        f"{version}+build.{build_id}" if build_id else version
                    )
        except Exception:
            pass

        outcome = str(outcome or "").strip().upper()
        if outcome not in _COMPLETE_OUTCOMES | _INCOMPLETE_OUTCOMES:
            raise ValueError(f"不支持的验收终态: {outcome!r}")
        allow_incomplete = outcome in _INCOMPLETE_OUTCOMES
        artifact_layout = "project" if uses_layout_fn() else "canonical"

        if not any((directory / "findings.json").is_file() for directory in (state_dir, state_dir.parent)):
            from core.launch_phases.finding_settlement import auto_build_findings_json

            auto_build_findings_json(runtime)

        artifact_hashes: dict[str, str] = {}
        supervisor_payload: dict[str, Any] | None = None
        search_dirs = [state_dir, state_dir.parent]
        conventional_state = root / ".bugx" / "state"
        if conventional_state.is_dir() and all(
            Path(x) != conventional_state for x in search_dirs
        ):
            search_dirs.append(conventional_state)
        for key in ACCEPTANCE_ARTIFACT_KEYS:
            candidates = acceptance_artifact_candidates(key, project_layout=uses_layout_fn())
            found_file: Path | None = None
            for search_dir in search_dirs:
                for candidate in candidates:
                    candidate_path = search_dir / candidate
                    if candidate_path.is_symlink():
                        raise ValueError(f"验收工件不得为符号链接: {candidate_path}")
                    if candidate_path.is_file():
                        if found_file is not None:
                            raise ValueError(f"验收工件别名冲突: {key}")
                        found_file = candidate_path
            if found_file is None:
                raise ValueError(f"验收工件缺失: {key}")
            artifact_hashes[key] = hash_acceptance_artifact(found_file)
            if key == "audit-supervisor.json":
                try:
                    loaded = json.loads(read_acceptance_artifact(found_file).decode("utf-8"))
                    if isinstance(loaded, dict):
                        if loaded.get("coverage_sha256") and not loaded.get("coverage"):
                            from core.supervisor.state_store import read_coverage_for
                            sidecar = read_coverage_for(
                                found_file, int(loaded.get("revision") or 0),
                            )
                            if sidecar is not None:
                                loaded["coverage"] = sidecar
                        supervisor_payload = loaded
                except (OSError, UnicodeError, json.JSONDecodeError):
                    supervisor_payload = None

        debt_units = coverage_debt_units(supervisor_payload)
        coverage_complete: bool | None = None
        if debt_units is not None:
            coverage_complete = debt_units == 0
        stop_reason = runtime.get("lifecycle_stop_reason") or (
            "coverage_incomplete" if allow_incomplete else None
        )

        base_json_fn = _get_pp_attr("baseline_json", baseline_json)
        source_binding = build_source_binding(runtime, root, git_state)
        receipt_data = {
            "receipt_version": "1.1",
            "timestamp": time.time(),
            "git_commit": commit_hash,
            "engine_version": engine_version,
            "artifact_layout": artifact_layout,
            "host": runtime.get("host") or "unknown",
            "session_id": runtime.get("session_id"),
            "lifecycle_id": runtime.get("lifecycle_id"),
            "round_id": runtime.get("round_id"),
            "outcome": outcome,
            "allow_incomplete": allow_incomplete,
            "lifecycle_stop_reason": stop_reason,
            "polling_policy": runtime.get("polling_policy"),
            "fix_mode": (base_json_fn() or {}).get("mode", "auto"),
            "coverage_debt_units": debt_units,
            "coverage_complete": coverage_complete,
            "source_binding": source_binding,
            "artifact_hashes": artifact_hashes,
            "round_delta": {
                "lifecycle_cycles_completed": runtime.get("lifecycle_cycles_completed", 0),
                "lifecycle_findings_total": runtime.get("lifecycle_findings_total", 0),
                "lifecycle_credited_total": runtime.get("lifecycle_credited_total", 0),
                "effective_total_seconds": runtime.get("effective_total_seconds", 0),
            },
        }
        secure_atomic.atomic_write_json(
            receipt_path, receipt_data, verifier=_verify_receipt_before_publish,
        )
        # 仅在真实生命周期布局下镜像到上一级；项目根没有可镜像的父级。
        if uses_layout_fn() and state_dir.parent != state_dir and state_dir.parent.is_dir():
            mirror_receipt = state_dir.parent / "acceptance-evidence-receipt.json"
            secure_atomic.atomic_write_json(
                mirror_receipt, receipt_data, verifier=_verify_receipt_before_publish,
            )
        return receipt_path
    except Exception as exc:
        append_runtime_event(runtime, "warning", time.time(), f"acceptance_receipt_failed: {exc}")
        return None


def git_repo_root(start: Path) -> Path | None:
    """从 ``start`` 向上找 git 仓库根（不依赖 CWD）。"""
    try:
        current = start.resolve()
    except Exception:
        return None
    for candidate in [current, *current.parents]:
        try:
            if (candidate / ".git").exists():
                return candidate
        except OSError:
            continue
    return None


def resolve_receipt_artifact_dirs(receipt_path: Path, data: dict) -> list[Path]:
    """收据工件目录候选（索引收据与密封件收据统一解析）。"""
    parent = receipt_path.parent
    dirs: list[Path] = []
    bundle = str(data.get("sealed_bundle") or "").strip()
    if bundle:
        raw = Path(bundle)
        if raw.is_absolute():
            anchors = [raw]
        else:
            anchors = [parent / raw, parent.parent / raw]
            repo_root = git_repo_root(receipt_path)
            if repo_root is not None:
                anchors.append(repo_root / raw)
        for cand in anchors:
            if cand.is_dir():
                dirs.append(cand)
                if (cand / "state").is_dir():
                    dirs.append(cand / "state")
                break
    dirs.append(parent)
    if parent.name in {"receipts", "state"} and parent.parent.is_dir():
        dirs.append(parent.parent)
    if (parent / "state").is_dir():
        dirs.append(parent / "state")
    # 约定状态目录兜底（与 write_acceptance_receipt 的搜索链对称）：布局回退态
    # 下收据落项目根，而 supervisor/runtime 工件按惯例在 <项目根>/.bugx/state。
    # 缺这条会以「工件缺失」误杀真实密封件（fault-recovery e2e 实测）。
    for anchor in (parent, parent.parent):
        conventional = anchor / ".bugx" / "state"
        if conventional.is_dir() and conventional not in dirs:
            dirs.append(conventional)
    return dirs


class ReceiptVerificationResult(tuple):
    """标准化验收凭证收据核验结果元组。"""

    def __new__(cls, verified: bool, reason: str):
        return super().__new__(cls, (bool(verified), str(reason)))

    @property
    def verified(self) -> bool:
        return self[0]

    @property
    def reason(self) -> str:
        return self[1]

    def get(self, key: str, default: Any = None) -> Any:
        if key == "verified":
            return self[0]
        if key in ("reason", "note", "message"):
            return self[1]
        return default


def validate_source_binding(data: Mapping[str, Any]) -> str | None:
    """Validate the DOC-013 source binding block; return an error or None."""
    binding = data.get("source_binding")
    if not isinstance(binding, dict):
        return "缺少 source_binding"
    if binding.get("schema") != 1:
        return "source_binding.schema 必须为 1"
    kind = binding.get("kind")
    if kind not in ("acceptance", "index"):
        return "source_binding.kind 必须是 acceptance/index"
    status = binding.get("status")
    if status not in ("bound", "dirty_declared", "partial", "unknown"):
        return "source_binding.status 非法"
    new_dirty = binding.get("new_dirty_paths")
    runtime_paths = binding.get("runtime_state_paths")
    if not isinstance(runtime_paths, list):
        return "source_binding.runtime_state_paths 必须是数组"
    if isinstance(new_dirty, list) and set(new_dirty) & set(runtime_paths):
        return "source_binding.new_dirty_paths 与 runtime_state_paths 不得重叠"
    outcome = str(data.get("outcome") or "").strip().upper()
    if outcome in _COMPLETE_OUTCOMES:
        if status not in ("bound", "dirty_declared"):
            return f"COMPLETE 收据的 source_binding.status 不能是 {status!r}"
        if binding.get("dirty_scan_end") != "ok":
            return "COMPLETE 收据要求 dirty_scan_end=ok"
        if kind == "acceptance" and binding.get("start_capture") not in ("ok", "resumed"):
            return "COMPLETE 收据要求起点快照可用"
        if status == "bound" and new_dirty != []:
            return "bound 收据的 new_dirty_paths 必须为空数组"
        if status == "dirty_declared":
            if not isinstance(new_dirty, list) or not new_dirty:
                return "dirty_declared 收据的 new_dirty_paths 必须非空"
            if binding.get("worktree_digest_status") not in (
                "ok", "skipped_bounds", "skipped_missing", "skipped_non_file",
            ):
                return "dirty_declared 收据的 worktree_digest_status 非法"
    return None


def verify_acceptance_receipt(
    receipt_path: Path, expected_head: str | None = None,
) -> ReceiptVerificationResult:
    """校验标准化验收凭证收据完整性与 SHA-256 哈希 (DOC-154)。"""
    if receipt_path.is_symlink() or not receipt_path.is_file():
        return ReceiptVerificationResult(False, f"收据文件不存在或不是普通文件: {receipt_path}")
    try:
        data = json.loads(read_acceptance_artifact(receipt_path).decode("utf-8"))
        if not isinstance(data, dict):
            return ReceiptVerificationResult(False, "收据必须是 JSON 对象")
        if str(data.get("receipt_version") or "") != "1.1":
            return ReceiptVerificationResult(
                False, "旧收据版本请重建（要求 receipt_version=1.1）",
            )
        git_commit = str(data.get("git_commit") or "")
        if not _GIT_SHA_RE.fullmatch(git_commit):
            return ReceiptVerificationResult(
                False, "git_commit 必须是 40/64 位小写十六进制",
            )
        if expected_head is not None and git_commit != str(expected_head):
            return ReceiptVerificationResult(
                False,
                f"收据绑定 {git_commit[:8]}，当前树期望 {str(expected_head)[:8]}",
            )
        engine_version = str(data.get("engine_version") or "")
        if not engine_version or engine_version == "unknown":
            return ReceiptVerificationResult(False, "缺少有效的 Engine Version 声明")
        if "+build." not in engine_version:
            return ReceiptVerificationResult(
                False,
                f"Engine Version 声明必须带 build id（形如 0.1.0+build.N）："
                f"当前为 {engine_version!r}——收据无法自证是哪个引擎版本产出的",
            )
        validate_receipt_outcome(data)
        binding_error = validate_source_binding(data)
        if binding_error:
            return ReceiptVerificationResult(False, binding_error)
        hashes = validate_acceptance_artifact_hashes(data.get("artifact_hashes"))

        located: dict[str, Path] = {}
        for fname, expected_hash in hashes.items():
            try:
                found_file = resolve_acceptance_artifact(receipt_path, data, fname)
            except ReceiptArtifactError as exc:
                return ReceiptVerificationResult(False, str(exc))
            actual = hash_acceptance_artifact(found_file)
            if actual != expected_hash:
                return ReceiptVerificationResult(
                    False, f"工件哈希漂移: {fname} 预期 {expected_hash}，实际 {actual}"
                )
            located[fname] = found_file

        artifact_files = {
            "audit-supervisor.json": located["audit-supervisor.json"],
            "bugx-life.json": located["bugx-life.json"],
        }
        contract_errors, _contract_warnings = verify_receipt_coverage_contract(
            data,
            artifact_files,
            sealed_life_required=False,
        )
        if contract_errors:
            return ReceiptVerificationResult(False, "覆盖债务口径校验失败: " + "；".join(contract_errors[:3]))
        terminal_errors, _terminal_warnings = verify_receipt_terminal_contract(data)
        if terminal_errors:
            return ReceiptVerificationResult(False, "终态口径校验失败: " + "；".join(terminal_errors[:3]))
        return ReceiptVerificationResult(True, "验收收据校验通过")
    except Exception as exc:
        return ReceiptVerificationResult(False, f"收据解析异常: {exc}")
