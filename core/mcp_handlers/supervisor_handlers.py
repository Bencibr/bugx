#!/usr/bin/env python3
"""core/mcp_handlers/supervisor_handlers.py - Supervisor 控制平面工具处理器 (DOC-070)。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from core.supervisor import audit_supervisor
import core.bugx_paths as bugx_paths
from core.coverage import coverage_bootstrap
from core.coverage import module_coverage
import core.secure_atomic as secure_atomic

try:
    from core.supervisor.claim_sync import pid_is_alive
    from core.supervisor.lease_manager import normalize_worker_id
    from core.supervisor.supervisor_models import VALID_COVERAGE_STATES, worker_attempts_exhausted
except ImportError:  # pragma: no cover - core-package fallback
    from core.supervisor.claim_sync import pid_is_alive
    from core.supervisor.lease_manager import normalize_worker_id
    from core.supervisor.supervisor_models import VALID_COVERAGE_STATES, worker_attempts_exhausted

from core.supervisor.worker_execution import (
    RECOVERY_REQUIRED_EXIT_CODE,
    run_bounded,
)

from .base import (
    McpProtocolError,
    bool_argument,
    check_json_depth_and_keys,
    number_argument,
    optional_string,
    optional_string_array_argument,
    project_state,
    serialize_value,
    status_payload_safe,
    string_array_argument,
    validate_checkpoint_sizes,
)


_CHECKPOINT_ZERO_TEXT = re.compile(r"[+-]?0+(?:\.0+)?\Z")
logger = logging.getLogger(__name__)


def checkpoint_life_delta(arguments: Mapping[str, object]) -> int | float:
    """Accept the MCP wire form of exact zero without weakening the invariant.

    Some ACP models serialize the schema's numeric constant as the string
    "0". Textual input is accepted only when it is an unambiguous decimal
    representation of zero; non-zero text and all other types continue
    through the strict numeric validator and are rejected.
    """
    raw = arguments.get("life_delta", 0.0)
    if isinstance(raw, str):
        if not _CHECKPOINT_ZERO_TEXT.fullmatch(raw.strip()):
            raise McpProtocolError("life_delta 必须是数字")
        raw = 0.0
    value = number_argument({"life_delta": raw}, "life_delta", 0.0)
    # CORE-405 契约：``life_delta`` 必须是 **0**。此前只由 MCP JSON Schema 的
    # ``const: 0`` 保证——绕过 schema 的调用方（引擎 CLI / 库直调 handler /
    # 内部编排）可以把 1.5 直接写进 checkpoint，破坏生命周期账本。
    # 这里补第二道闸（与 L4 审计 A4「区间只在 schema 层」同类修复）。
    if float(value) != 0.0:
        raise McpProtocolError(
            f"life_delta 必须为 0（收到 {value!r}）：非 0 会改写生命账本"
        )
    return value


def _qualified_run_id(current: Mapping[str, object] | None,
                      explicit: object) -> str | None:
    """PE-20261005-003: Supervisor run_id 归一化为 polling 限定形式。

    - 显式缺省 → 派生 `lifecycle-{polling_id}-{lifecycle_id}`；
    - 显式裸形式 `lifecycle-{lifecycle_id}` → 归一化为 polling 限定（堵跨轮撞键旁路）；
    - 其余显式值（会话 UUID 等）原样保留；
    - polling 上下文缺失时无法归一化，保留显式值或返回 None。
    """
    lifecycle_id = str((current or {}).get("lifecycle_id") or "").strip()
    polling_id = str((current or {}).get("polling_id") or "").strip()
    qualified = (
        f"lifecycle-{polling_id}-{lifecycle_id}"
        if lifecycle_id and polling_id else None
    )
    value = explicit.strip() if isinstance(explicit, str) else None
    if not value:
        return qualified
    if qualified and value == f"lifecycle-{lifecycle_id}":
        return qualified
    return value


def handle_supervisor_start(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_start"
    service._require_role(arguments, name, "host")
    clean_aborted = arguments.get("clean_aborted", False)
    if not isinstance(clean_aborted, bool):
        raise McpProtocolError("clean_aborted 必须是布尔值")
    active = service._scope()
    # D5 前置校验：Session 与门禁状态检查
    if active.runtime.is_file():
        try:
            runtime_data = json.loads(active.runtime.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            runtime_data = None
        if isinstance(runtime_data, dict):
            session_st = runtime_data.get("session_state")
            run_st = runtime_data.get("state")
            startup_res = runtime_data.get("startup_result")
            if run_st == "aborted" or session_st == "aborted":
                if clean_aborted:
                    runtime_data.update({
                        "state": "idle",
                        "active": False,
                        "session_state": "ready",
                        "startup_result": "clean_aborted",
                        "polling_stop_reason": None,
                        "lifecycle_stop_reason": None,
                    })
                    try:
                        secure_atomic.atomic_write_json(active.runtime, runtime_data)
                    except OSError as exc:
                        raise McpProtocolError(
                            f"无法清理已中断运行态: {exc}"
                        ) from exc
                    startup_res = "clean_aborted"
                    logger.warning(
                        "clean_aborted=true: cleared the aborted start gate "
                        "(run_state=%s, session_state=%s)",
                        run_st,
                        session_st,
                    )
                else:
                    return {
                        "status": "ABORTED_SESSION_ACTION_REQUIRED",
                        "interactive_required": True,
                        "gate": "aborted_session",
                        "next_action": "RECOVER_OR_NEW_SESSION",
                        "detail": "检测到已中断的会话，请先恢复或新建会话后再启动 Supervisor",
                    }
            if startup_res in {"blocked", "gated"}:
                return {
                    "status": "STARTUP_GATE_BLOCKED",
                    "interactive_required": True,
                    "gate": "startup_gate",
                    "next_action": "RESOLVE_STARTUP_GATE",
                    "detail": "启动门禁未通过，请先解决启动门禁阻断项",
                }
    coverage_state = coverage_bootstrap.inspect(service.root)
    if coverage_state.get("needs_bootstrap"):
        return service._coverage_bootstrap_gate(coverage_state)
    if coverage_state.get("blocked"):
        raise McpProtocolError(str(coverage_state.get("detail") or "覆盖清单门禁失败"))
    manifest = Path(str(coverage_state.get("path") or ""))
    strict_errors = module_coverage.startup_gate_errors(
        service.root, manifest, allow_business_partial=True,
    )
    if strict_errors:
        return {
            "status": "COVERAGE_MANIFEST_UNTRUSTED",
            "interactive_required": True,
            "next_action": "REBUILD_COVERAGE",
            "gate": "coverage_integrity",
            "multiple": False,
            "path": str(manifest),
            "errors": strict_errors[:20],
            "detail": "自动审查拒绝使用未通过符号/关系图完整性校验的覆盖清单",
        }
    try:
        current = bugx_paths.read_current(service.root)
    except (OSError, ValueError):
        # 显式 run_id 的调用方可能来自无完整布局的上下文；归一化尽力而为
        current = None
    run_id = _qualified_run_id(current, arguments.get("run_id"))
    if not isinstance(run_id, str) or not run_id.strip():
        raise McpProtocolError("run_id 必须是非空字符串")
    # Project/Session/Round/Life/plan 绑定：优先使用调用方显式传入，否则从当前 lifecycle 推导
    project_id = optional_string(arguments, "project_id")
    session_id = optional_string(arguments, "session_id")
    round_id = optional_string(arguments, "round_id")
    life_id = optional_string(arguments, "life_id")
    life_kind = arguments.get("life_kind", "mine")
    if life_kind not in {"mine", "fix"}:
        raise McpProtocolError("life_kind 必须是 mine 或 fix")
    plan_hash = optional_string(arguments, "plan_hash")
    if project_id is None:
        try:
            current = bugx_paths.read_current(service.root)
            project_id = current.get("project_id") or active.root.name
        except Exception:
            project_id = None
    if session_id is None:
        try:
            current = bugx_paths.read_current(service.root)
            session_id = current.get("polling_id")
        except Exception:
            session_id = None
    if round_id is None:
        round_id = run_id
    supervisor = service.get_supervisor(budget=service._budget(arguments))
    reg_info = service.register_host() if hasattr(service, "register_host") else {}
    try:
        state = supervisor.start(
            life_score=number_argument(arguments, "life_score", 1.0),
            coverage_units=service._coverage_units(),
            run_id=run_id,
            project_id=project_id,
            session_id=session_id,
            round_id=round_id,
            life_id=life_id,
            life_kind=str(life_kind),
            plan_hash=plan_hash,
        )
        payload = project_state(state)
        payload["joined"] = False
        payload["host_id"] = getattr(service, "host_id", None)
        payload["active_host_count"] = reg_info.get("active_host_count", 1)
        payload["active_hosts"] = reg_info.get("active_hosts", [])
        return payload
    except audit_supervisor.RunAlreadyStarted:
        existing = supervisor.status()
        join_active = arguments.get("join_active", True)
        if not isinstance(join_active, bool):
            raise McpProtocolError("join_active 必须是布尔值")
        if not join_active and existing.run_id != run_id:
            raise
        if existing.status in {
            audit_supervisor.Status.COMPLETE,
            audit_supervisor.Status.FAILED,
            audit_supervisor.Status.INCOMPLETE,
        }:
            if existing.run_id != run_id:
                raise
        if existing.life_kind != str(life_kind):
            raise McpProtocolError(
                f"活跃 run 的 life_kind 为 {existing.life_kind}，与请求的 {life_kind} 冲突，拒绝混入",
                code=-32602,
            )
        if plan_hash is not None and existing.plan_hash is not None and existing.plan_hash != plan_hash:
            raise McpProtocolError(
                f"活跃 run 的 plan_hash ({existing.plan_hash}) 与当前请求不一致，拒绝混入",
                code=-32602,
            )
        from core.supervisor import host_registry
        existing_proto = getattr(existing, "supervisor_protocol_version", 1)
        if existing_proto != host_registry.SUPERVISOR_PROTOCOL_VERSION:
            raise McpProtocolError(
                f"[HOST_PROTOCOL_MISMATCH] 活跃 run 协议版本 {existing_proto} "
                f"与当前宿主协议版本 {host_registry.SUPERVISOR_PROTOCOL_VERSION} 不兼容",
                code=-32602,
            )
        # Reuse / Join must expose the same gate decision as status.
        return {
            **service._status_payload(supervisor),
            "reused": True,
            "joined": True,
            "host_id": getattr(service, "host_id", None),
            "active_host_count": reg_info.get("active_host_count", 1),
            "active_hosts": reg_info.get("active_hosts", []),
        }


def handle_supervisor_reset_budget(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Open a new budget epoch without discarding findings or coverage."""
    name = "bugx_supervisor_reset_budget"
    service._require_role(arguments, name, "host")
    expected_revision = arguments.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise McpProtocolError("expected_revision 必须是非负整数")
    force = bool_argument(arguments, "force", False)
    renew_wall_clock = bool_argument(arguments, "renew_wall_clock", False)
    try:
        service.get_supervisor(budget=service._budget(arguments)).reset_budget(
            expected_revision=expected_revision,
            force=force,
            renew_wall_clock=renew_wall_clock,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc)) from exc
    return status_payload_safe(service, service.get_supervisor(), mutation_committed=True)


def handle_supervisor_findings(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """DOC-230 §3.8 第 4 项：severity 修复通道（host-only）。

    规格要求历史脏 severity「可修复而非永久毒化」。边界与 CLI 一致：只改
    ``severity``，不改 ``confirmation``；值必须命中写侧词表；真实变更写
    ``finding_severity_repaired`` 审计事件；幂等调用不推进 revision。
    返回修复结果本身（含 changed/revision），便于调用方断言"是否真的改了"。
    """
    name = "bugx_supervisor_findings"
    service._require_role(arguments, name, "host")
    fix_severity = arguments.get("fix_severity", False)
    if not isinstance(fix_severity, bool):
        raise McpProtocolError("fix_severity 必须是布尔值")
    if not fix_severity:
        raise McpProtocolError(
            "findings 目前仅支持 fix_severity=true（只读汇总请用 status / coverage）"
        )
    finding = arguments.get("finding")
    if not isinstance(finding, str) or not finding.strip():
        raise McpProtocolError("finding 必须是非空字符串")
    severity = arguments.get("severity")
    if not isinstance(severity, str) or not severity.strip():
        raise McpProtocolError("severity 必须是非空字符串")
    reason = arguments.get("reason")
    if reason is not None and (not isinstance(reason, str) or not reason.strip()):
        raise McpProtocolError("reason 若提供必须是非空字符串")
    expected_revision = arguments.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise McpProtocolError("expected_revision 必须是非负整数")
    supervisor = service.get_supervisor()
    try:
        result = supervisor.fix_finding_severity(
            finding=finding,
            severity=severity,
            reason=reason,
            expected_revision=expected_revision,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc)) from exc
    result = dict(result)
    result["status"] = "REPAIRED" if result.get("changed") else "UNCHANGED"
    return result


def handle_supervisor_rebind_target(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Bind the run to a deliberately rebuilt workspace target fingerprint.

    重绑只迁移 Supervisor 的目标指纹，不读写任何验收收据：收据是封存时刻的证据
    （L5-C3 不可篡改），封存后工件再变化由核验器如实报告为漂移，不得靠改写收据抹平。
    """
    name = "bugx_supervisor_rebind_target"
    service._require_role(arguments, name, "host")
    reason = arguments.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise McpProtocolError("reason 必须是非空字符串")
    expected_revision = arguments.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise McpProtocolError("expected_revision 必须是非负整数")
    supervisor = service.get_supervisor()
    gate = service._status_payload(supervisor).get("parallel_gate", {})
    if not gate.get("target_drift"):
        result = service._status_payload(service.get_supervisor())
        result.update({
            "rebound": False,
            "rebind_skipped_reason": "target_not_drifted",
        })
        return result
    try:
        supervisor.rebind_target(
            reason=reason,
            expected_revision=expected_revision,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc)) from exc
    result = service._status_payload(service.get_supervisor())
    result["rebound"] = True
    if result.get("status") == "BUDGET_EXHAUSTED":
        result["budget_exhausted_hint"] = (
            "当前 run 仍处于 BUDGET_EXHAUSTED；请在确认继续挖掘后调用 "
            "bugx_supervisor_reset_budget(caller_role='host', renew_wall_clock=true) 恢复预算再派发 Worker。"
        )
    return result


def handle_supervisor_sync_finding_decisions(
    service: Any, arguments: Mapping[str, object],
) -> dict[str, object]:
    """Import only validated decisions from the active lifecycle report."""
    name = "bugx_supervisor_sync_finding_decisions"
    service._require_role(arguments, name, "host")
    expected_revision = arguments.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise McpProtocolError("expected_revision 必须是非负整数", code=-32602)
    canonicalize_report_identity = arguments.get("canonicalize_report_identity", False)
    if not isinstance(canonicalize_report_identity, bool):
        raise McpProtocolError("canonicalize_report_identity 必须是布尔值", code=-32602)
    supervisor = service.get_supervisor()
    try:
        supervisor.sync_finding_decisions_audited(
            expected_revision=expected_revision,
            canonicalize_report_identity=canonicalize_report_identity,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc
    return status_payload_safe(service, supervisor, mutation_committed=True)


def handle_supervisor_verify_finding(
    service: Any, arguments: Mapping[str, object],
) -> dict[str, object]:
    """Run engine-owned dual positive plus fixed negative verification."""
    name = "bugx_supervisor_verify_finding"
    service._require_role(arguments, name, "host")
    finding = arguments.get("finding")
    if not isinstance(finding, str) or not finding.strip():
        raise McpProtocolError("finding 必须是非空字符串", code=-32602)
    recipe = arguments.get("recipe")
    if not isinstance(recipe, Mapping):
        raise McpProtocolError("recipe 必须是对象", code=-32602)
    expected_revision = arguments.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise McpProtocolError("expected_revision 必须是非负整数", code=-32602)
    request_id = arguments.get("request_id")
    if request_id is not None and (
        not isinstance(request_id, str) or not request_id.strip()
    ):
        raise McpProtocolError("request_id 必须是非空字符串", code=-32602)
    try:
        return service.get_supervisor().verify_finding(
            finding=finding,
            recipe=recipe,
            expected_revision=expected_revision,
            request_id=request_id,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc
    except (ValueError, OSError) as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc


def handle_supervisor_confirm_finding(
    service: Any, arguments: Mapping[str, object],
) -> dict[str, object]:
    """Apply one host-owned Finding decision in the Supervisor transaction."""
    name = "bugx_supervisor_confirm_finding"
    service._require_role(arguments, name, "host")
    finding_id = arguments.get("finding_id")
    if not isinstance(finding_id, str) or not finding_id.strip():
        raise McpProtocolError("finding_id 必须是非空字符串", code=-32602)
    decision = arguments.get("decision")
    if not isinstance(decision, str) or decision not in {"confirmed", "rejected"}:
        raise McpProtocolError(
            "decision 只能是 confirmed 或 rejected", code=-32602,
        )
    reason = arguments.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise McpProtocolError(
            "reason 必须是非空字符串（最多2000字符）", code=-32602,
        )
    expected_revision = arguments.get("expected_revision")
    if expected_revision is not None and (
        isinstance(expected_revision, bool)
        or not isinstance(expected_revision, int)
        or expected_revision < 0
    ):
        raise McpProtocolError("expected_revision 必须是非负整数", code=-32602)
    rejection_class = arguments.get("rejection_class")
    if rejection_class is not None and (
        not isinstance(rejection_class, str) or not rejection_class.strip()
    ):
        raise McpProtocolError("rejection_class 必须是非空字符串", code=-32602)
    root_cause_verified = arguments.get("root_cause_verified")
    if root_cause_verified is not None and not isinstance(root_cause_verified, bool):
        raise McpProtocolError("root_cause_verified 必须是布尔值", code=-32602)
    oracle = arguments.get("oracle")
    if oracle is not None and not isinstance(oracle, Mapping):
        raise McpProtocolError("oracle 必须是对象", code=-32602)
    remediation = arguments.get("remediation")
    if remediation is not None and not isinstance(remediation, Mapping):
        raise McpProtocolError("remediation 必须是对象", code=-32602)
    target_platform = arguments.get("target_platform")
    if target_platform is not None and (
        not isinstance(target_platform, str) or not target_platform.strip()
    ):
        raise McpProtocolError("target_platform 必须是非空字符串", code=-32602)

    supervisor = service.get_supervisor()
    try:
        # L1-ADV-D1：裁决证据由引擎核验 receipt 派生并自检，缺料即 fail-closed；
        # handler 不再自己写 confirmation（旧实现只写 {state,reason,at} 必然堵死 post）。
        severity = arguments.get("severity")
        if severity is not None and (
            not isinstance(severity, str) or not severity.strip()
        ):
            raise McpProtocolError("severity 必须是非空字符串", code=-32602)
        supervisor.confirm_finding(
            finding=finding_id.strip(),
            decision=decision,
            reason=reason,
            expected_revision=expected_revision,
            rejection_class=(
                rejection_class.strip() if isinstance(rejection_class, str) else None
            ),
            root_cause_verified=root_cause_verified,
            remediation=remediation,
            severity=severity,
            oracle=oracle,
            target_platform=(
                target_platform.strip() if isinstance(target_platform, str) else None
            ),
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc
    except ValueError as exc:
        # 确认门禁拒绝（缺引擎核验/证据不足/oracle 来源未核验）：明确拒绝而非静默成功。
        raise McpProtocolError(str(exc), code=-32602) from exc
    return status_payload_safe(service, supervisor, mutation_committed=True)


def handle_supervisor_bootstrap_coverage(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_bootstrap_coverage"
    service._require_role(arguments, name, "host")
    confirmed = arguments.get("confirmed", False)
    if not isinstance(confirmed, bool):
        raise McpProtocolError("confirmed 必须是布尔值")
    if not confirmed:
        state = coverage_bootstrap.inspect(service.root)
        return service._coverage_bootstrap_gate(state)
    try:
        return coverage_bootstrap.bootstrap(service.root, confirmed=True)
    except coverage_bootstrap.CoverageBootstrapError as exc:
        raise McpProtocolError(f"{exc.code}: {exc}") from exc


def _uninitialized_status_payload(service: Any, reason: str = "") -> dict[str, object]:
    role = getattr(service, "role", "host") or "host"
    root_str = str(getattr(service, "root", "."))
    return {
        "status": "UNINITIALIZED",
        "initialized": False,
        "next_action": "INITIALIZE_PROJECT",
        "root": root_str,
        "gate": "initialization_gate",
        "polling_allowed": False,
        "install_command": f"bugx install --root . --agent {role} --non-interactive",
        "detail": (
            f"项目尚未完成 BugX 工作区初始化: {reason}"
            if reason
            else "项目尚未完成 BugX 工作区初始化，缺少 .bugx/ 布局；请先执行初始化或通过宿主安装配置"
        ),
    }


def _attach_runtime_health(service: Any, payload: dict[str, object]) -> dict[str, object]:
    """Attach bounded runtime health alerts & engine sync status when actionable."""
    try:
        from core.runtime import health_probe

        root = getattr(service, "root", None)
        if root is not None:
            alerts = health_probe.collect_runtime_health_alerts(Path(root))
            if alerts:
                payload["health_alerts"] = alerts
    except Exception:
        pass
    sync_status = getattr(service, "_engine_sync_status", None)
    if isinstance(sync_status, Mapping) and sync_status.get("synced"):
        payload["engine_sync"] = dict(sync_status)
    return payload


def _normalize_coverage_unit_alias(unit_id: str, coverage_map: Mapping[str, object]) -> str:
    """Resolve bilingual unit prefix aliases (``internal:`` <-> ``内部:``, ``business:`` <-> ``业务:``)."""
    if unit_id in coverage_map:
        return unit_id
    for src_prefix, dst_prefix in (
        ("internal:", "内部:"),
        ("内部:", "internal:"),
        ("business:", "业务:"),
        ("业务:", "business:"),
    ):
        if unit_id.startswith(src_prefix):
            candidate = dst_prefix + unit_id[len(src_prefix):]
            if candidate in coverage_map:
                return candidate
    return unit_id


def _lifecycle_is_terminal(supervisor: Any) -> bool:
    from core.supervisor import lifecycle_state

    try:
        return lifecycle_state.is_terminal(
            lifecycle_state.path_for(supervisor.state_path)
        )
    except Exception:
        return False


def handle_supervisor_status(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    try:
        supervisor = service.get_supervisor()
    except Exception as exc:
        return _uninitialized_status_payload(service, str(exc))
    since_revision = arguments.get("since_revision")
    if since_revision is not None and isinstance(since_revision, int):
        try:
            snap = getattr(supervisor, "poll_snapshot", None)
            snap = snap(since_revision) if callable(snap) else None
            if isinstance(snap, Mapping):
                terminal = bool(snap.get("lifecycle_terminal"))
                return {
                    "revision": snap.get("revision"),
                    "changed": False,
                    "status": snap.get("status"),
                    "next_action": "LIFECYCLE_SEALED" if terminal else "POLL_LATER",
                    "lifecycle_terminal": terminal,
                    "root": str(service.root),
                }
            cur_state = supervisor.status()
            if cur_state.revision == since_revision:
                terminal = _lifecycle_is_terminal(supervisor)
                return {
                    "revision": cur_state.revision,
                    "changed": False,
                    "status": cur_state.status.value,
                    "next_action": "LIFECYCLE_SEALED" if terminal else "POLL_LATER",
                    "lifecycle_terminal": terminal,
                    "root": str(service.root),
                }
        except Exception:
            pass
    return _attach_runtime_health(service, dict(service._status_payload(supervisor)))


def handle_supervisor_gate(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    try:
        supervisor = service.get_supervisor()
    except Exception as exc:
        role = getattr(service, "role", "host") or "host"
        root_str = str(getattr(service, "root", "."))
        return {
            "status": "UNINITIALIZED",
            "initialized": False,
            "next_action": "INITIALIZE_PROJECT",
            "parallel_gate": None,
            "gate": "initialization_gate",
            "polling_allowed": False,
            "root": root_str,
            "install_command": f"bugx install --root . --agent {role} --non-interactive",
            "detail": f"项目尚未完成 BugX 工作区初始化: {exc}；请先通过受控入口初始化",
        }
    since_revision = arguments.get("since_revision")
    if since_revision is not None and isinstance(since_revision, int):
        try:
            snap = getattr(supervisor, "poll_snapshot", None)
            snap = snap(since_revision) if callable(snap) else None
            if isinstance(snap, Mapping):
                terminal = bool(snap.get("lifecycle_terminal"))
                return {
                    "revision": snap.get("revision"),
                    "changed": False,
                    "next_action": "LIFECYCLE_SEALED" if terminal else "POLL_LATER",
                    "lifecycle_terminal": terminal,
                }
            cur_state = supervisor.status()
            if cur_state.revision == since_revision:
                terminal = _lifecycle_is_terminal(supervisor)
                return {
                    "revision": cur_state.revision,
                    "changed": False,
                    "next_action": "LIFECYCLE_SEALED" if terminal else "POLL_LATER",
                    "lifecycle_terminal": terminal,
                }
        except Exception:
            pass
    status = service._status_payload(supervisor)
    gate = status.get("parallel_gate")
    if not isinstance(gate, Mapping):
        # ``_status_payload`` deliberately returns a compact NO_RUN payload
        # before the host has called ``start``.  Keep the read-only gate
        # facade total instead of turning that valid lifecycle state into a
        # server-side KeyError during an ACP tools/call.
        return {
            "status": status.get("status", "NO_RUN"),
            "next_action": status.get("next_action", "START_RUN"),
            "root": status.get("root", str(service.root)),
        }
    return _attach_runtime_health(service, {**gate, "next_action": status["next_action"]})


def _attach_coverage_views(
    service: Any,
    payload: dict[str, object],
    coverage: Mapping[str, object],
) -> dict[str, object]:
    """给 coverage 响应附加统一 summary 与共享覆盖原始条数（只读、软降级）。"""
    from core.supervisor.observability import summarize_coverage
    from core.supervisor.shared_coverage import shared_coverage_summary

    payload["summary"] = summarize_coverage(coverage)
    try:
        state_path = service._scope().supervisor
    except Exception:
        state_path = None
    try:
        payload["shared_coverage"] = shared_coverage_summary(
            Path(str(getattr(service, "root", "."))),
            state_path=state_path,
            validate=False,
        )
    except Exception as exc:  # noqa: BLE001 - 观测面保持 total
        payload["shared_coverage"] = {"validated": False, "error": str(exc)}
    return payload


def handle_supervisor_coverage(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Read one coverage unit or changes after an event sequence cursor."""
    try:
        state = service.get_supervisor().status()
    except audit_supervisor.NoRunError as exc:
        # 已初始化但 run 尚未 start：与 status/gate 使用同一状态分类。
        # 绝不能把“未开跑”兜底成 INITIALIZE_PROJECT——那会让宿主去重装
        # 而不是 START_RUN（实测 coverage 与 status 两个门面互相矛盾）。
        return _attach_coverage_views(
            service,
            {
                "status": "NO_RUN",
                "initialized": True,
                "next_action": "START_RUN",
                "coverage": {},
                "revision": 0,
                "root": str(getattr(service, "root", ".")),
                "detail": f"当前 lifecycle 尚未启动 run，coverage 为空: {exc}",
            },
            {},
        )
    except Exception as exc:
        return _attach_coverage_views(
            service,
            {
                "status": "UNINITIALIZED",
                "initialized": False,
                "next_action": "INITIALIZE_PROJECT",
                "coverage": {},
                "revision": 0,
                "detail": f"项目尚未完成 BugX 工作区初始化: {exc}",
            },
            {},
        )
    unit_id = arguments.get("unit_id")
    since = arguments.get("since_revision", 0)
    status_filter = arguments.get("status_filter")
    if unit_id is not None and (not isinstance(unit_id, str) or not unit_id.strip()):
        raise McpProtocolError("unit_id 必须是非空字符串")
    if isinstance(since, bool) or not isinstance(since, int) or since < 0:
        raise McpProtocolError("since_revision 必须是非负整数")
    if status_filter is not None and (
        not isinstance(status_filter, str)
        or status_filter not in VALID_COVERAGE_STATES
    ):
        raise McpProtocolError("status_filter 必须是有效 coverage 状态")
    blocked_reasons = {
        unit: "worker_attempts_exhausted"
        for unit, status in state.coverage.items()
        if status == "blocked" and worker_attempts_exhausted(state, unit)
    }

    def respond(payload: dict[str, object], coverage_map: Mapping[str, object]) -> dict[str, object]:
        return _attach_coverage_views(service, payload, coverage_map)

    if unit_id is not None:
        unit_id = _normalize_coverage_unit_alias(unit_id, state.coverage)
        if unit_id not in state.coverage:
            raise McpProtocolError(f"未知 coverage unit: {unit_id}")
        if status_filter is None:
            selected = {unit_id: state.coverage[unit_id]}
            return respond({"coverage": selected, "revision": state.revision}, selected)
        coverage = (
            {unit_id: state.coverage[unit_id]}
            if state.coverage[unit_id] == status_filter
            else {}
        )
        return respond(
            {
                "coverage": coverage,
                "revision": state.revision,
                "status_filter": status_filter,
                "blocked_reasons": {
                    unit: reason
                    for unit, reason in blocked_reasons.items()
                    if unit in coverage
                },
            },
            coverage,
        )
    if status_filter is not None:
        coverage = {
            unit: status
            for unit, status in state.coverage.items()
            if status == status_filter
        }
        return respond(
            {
                "coverage": dict(sorted(coverage.items())),
                "since_revision": since,
                "revision": state.revision,
                "status_filter": status_filter,
                "blocked_reasons": {
                    unit: reason
                    for unit, reason in blocked_reasons.items()
                    if unit in coverage
                },
            },
            coverage,
        )
    changed: dict[str, str] = {}
    for event in state.history:
        if not isinstance(event, dict):
            continue
        event_revision = int(event.get("revision", event.get("seq", 0)) or 0)
        if event_revision <= since:
            continue
        updates = event.get("coverage_updates")
        if isinstance(updates, dict):
            changed.update({str(key): str(value) for key, value in updates.items()})
    return respond(
        {
            "coverage": dict(sorted(changed.items())),
            "since_revision": since,
            "revision": state.revision,
            "blocked_reasons": {
                unit: reason
                for unit, reason in blocked_reasons.items()
                if unit in changed
            },
        },
        changed,
    )


def _claim_unit_file(unit_id: str) -> str:
    """从 claim 的 unit_id 提取文件路径（与 task_scheduler 同口径）。"""
    try:
        from core.planning.judge_pipeline import unit_parts

        return unit_parts(unit_id)[0]
    except Exception:
        return ""


def _project_profile(root: Path) -> dict[str, Any]:
    """读取项目画像；缺失或损坏时返回空画像，由路径启发式兜底。"""
    path = root / ".bugx" / "knowledge" / "project-profile.json"
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _claim_test_surfaces(supervisor: Any, unit_id: str) -> dict[str, Any] | None:
    """按 unit 文件推导测试面建议；只读、无全仓扫描，失败由调用方记录。"""
    root_raw = getattr(supervisor, "workspace_root", None)
    if root_raw is None:
        return None
    root = Path(str(root_raw))
    unit_file = _claim_unit_file(unit_id)
    if not unit_file:
        return None
    from core.planning.surface_selector import select_surfaces

    document = select_surfaces(
        root,
        changed=[unit_file],
        include_graph=False,
        profile=_project_profile(root),
    )
    return {
        "schema_version": document["schema_version"],
        "unit_id": unit_id,
        "unit_file": unit_file,
        "basis": "unit-path",
        "advisory": True,
        "summary": document["summary"],
        "surfaces": document["surfaces"],
    }


def handle_supervisor_claim(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_claim"
    service._require_role(arguments, name, "worker")
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    worker_key = normalize_worker_id(worker_id)
    unit_ids = string_array_argument(arguments, "unit_ids")
    allow_bundle = arguments.get("allow_bundle", False)
    if not isinstance(allow_bundle, bool):
        raise McpProtocolError("allow_bundle 必须是布尔值")
    continue_worker = arguments.get("continue_worker", False)
    if not isinstance(continue_worker, bool):
        raise McpProtocolError("continue_worker 必须是布尔值")
    recover_expired = arguments.get("recover_expired", False)
    if not isinstance(recover_expired, bool):
        raise McpProtocolError("recover_expired 必须是布尔值")
    supersede_worker_id = arguments.get("supersede_worker_id")
    if supersede_worker_id is not None and (
        not isinstance(supersede_worker_id, str) or not supersede_worker_id.strip()
    ):
        raise McpProtocolError("supersede_worker_id 必须是非空字符串")

    if allow_bundle:
        # DOC-231 A4: Worker MCP 新 claim 禁止 allow_bundle=true。
        # 本地调度器保留 core 批量调用通道，防止 Worker 自报 bundle 扩大领取。
        raise McpProtocolError(
            "Worker MCP claim 禁止 allow_bundle=true；批量 claim 只能由本地 orchestrator core 调用"
        )
    supervisor = service.get_supervisor()
    if unit_ids is not None:
        # 缺陷 #7：schema 曾声明 ``maxItems: 5``（亲和任务包），而这里只接受单元
        # claim——声明比实现宽，按 schema 合法的 2~5 单元调用一律被拒。多单元
        # 批量领取是 core 本地调度器的特权（DOC-231 A4：Worker MCP 禁
        # ``allow_bundle=true`` 自扩领取），因此**收窄 schema** 而不是放宽治理：
        # MCP 侧契约就是「一次一个单元」，越界时报同一个上界。
        if not allow_bundle and len(unit_ids) != 1 and supersede_worker_id is None:
            raise McpProtocolError(
                "每个 Worker 每次只能领取一个 coverage unit（schema maxItems=1）；"
                "请拆分任务后再次 claim"
            )
        if len(unit_ids) < 1 or len(unit_ids) > 5:
            raise McpProtocolError("单次 claim 单元数必须在 1 到 5 之间")
    raw_pid = arguments.get("process_pid")
    process_pid = None
    if raw_pid is not None:
        process_pid = int(number_argument(arguments, "process_pid", 0, integer=True, minimum=1))
    # resource_keys 在 schema 中是可省略数组；宿主客户端常自动填 []。空数组
    # 语义等于「不声明资源键」，按未提供处理，避免合法的空列表被误判为非法。
    resource_keys = optional_string_array_argument(arguments, "resource_keys") or None
    # 缺陷 B（recover_expired=true）：同名单 worker 已终态时，一次调用完成
    # supersede 接手 —— 同一 worker_id 换新租约，继承原 unit_ids/artifact_root，
    # 宿主随后正常走 worker_start（无 PID）+ checkpoint。worker 不存在时退化为
    # 普通 claim；非终态（active/submitted）显式拒绝。
    recover_key: str | None = None
    if recover_expired and supersede_worker_id is None and continue_worker is False:
        existing = None
        try:
            snapshot = supervisor.status()
            existing = (getattr(snapshot, "claims", {}) or {}).get(worker_key)
        except Exception:
            existing = None  # 无 run 等场景交给 claim_worker 抛出规范错误
        if existing is not None:
            if existing.state in {"expired", "released"}:
                recover_key = worker_key
            elif existing.state == "superseded":
                raise McpProtocolError(
                    f"worker {worker_key} 已被 {existing.superseded_by or '其他 worker'} 接手；"
                    "recover_expired 仅适用于 expired/released claim",
                    code=-32602,
                )
            else:
                raise McpProtocolError(
                    "recover_expired 仅适用于终态（expired/superseded）claim："
                    f"worker {worker_key} 当前状态为 {existing.state}",
                    code=-32602,
                )
    write_access = arguments.get("write_access")
    if write_access is not None and not isinstance(write_access, bool):
        raise McpProtocolError("write_access 必须是布尔值", code=-32602)
    isolate_worktree = arguments.get("isolate_worktree", False)
    if not isinstance(isolate_worktree, bool):
        raise McpProtocolError("isolate_worktree 必须是布尔值", code=-32602)
    owner_host_id = optional_string(arguments, "owner_host_id") or getattr(service, "host_id", None)
    claim_kwargs: dict[str, Any] = {
        "lease_seconds": number_argument(arguments, "lease_seconds", 300.0),
        "unit_ids": unit_ids,
        "resource_keys": resource_keys,
        "expected_revision": arguments.get("expected_revision"),
        "process_pid": process_pid,
        "allow_bundle": allow_bundle,
        "supersede_worker_id": (
            recover_key if recover_key is not None else supersede_worker_id
        ),
        "continue_worker": continue_worker,
        "write_access": write_access,
        "isolate_worktree": isolate_worktree,
        "owner_host_id": owner_host_id,
        "worker_role": arguments.get("worker_role"),
        "preferred_affinity": arguments.get("preferred_affinity"),
    }
    try:
        claim_obj = supervisor.claim_worker(worker_id, **claim_kwargs)
    except audit_supervisor.RevisionConflict:
        # Multi-host concurrent claim self-heal: retry once against latest revision
        # because claim_worker itself enforces unit/resource/lease exclusivity.
        claim_kwargs["expected_revision"] = None
        claim_obj = supervisor.claim_worker(worker_id, **claim_kwargs)
    except audit_supervisor.ClaimRejected as exc:
        msg = str(exc)
        if msg.startswith("GLOBAL_AT_CAPACITY"):
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "RETRY_LATER",
                    "retry_after_ms": 1000,
                    "error_kind": "global_capacity",
                },
            ) from exc
        if msg.startswith("SETTLEMENT_DRAINING"):
            # DOC-SETTLE/F3：携带 pause_until（栅栏 deadline），宿主循环直接
            # 睡眠到该时刻，而不是 retry_after_ms 空转轮询。
            pause_until = None
            try:
                from core.supervisor import settlement_sync as _settlement_sync

                pause_until = (_settlement_sync.settlement_snapshot(
                    supervisor.status(),
                ) or {}).get("deadline")
            except Exception:
                pause_until = None
            # 结算排干期拒绝新租约；宿主按 WAIT_SETTLE 退避，
            # 在途 checkpoint/heartbeat 不受影响。
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "WAIT_SETTLE",
                    "retry_after_ms": 2000,
                    "pause_until": pause_until,
                    "error_kind": "settlement_draining",
                },
            ) from exc
        if "资源组正在被其他 worker 使用" in msg or "项目级文件租约冲突" in msg:
            suggested_units: list[str] = []
            try:
                snap = supervisor.status()
                raw_claims = getattr(snap, "active_claims", None) or ()
                claims_iter = raw_claims.values() if isinstance(raw_claims, Mapping) else raw_claims
                claimed_now = {
                    u
                    for c in claims_iter
                    for u in (getattr(c, "unit_ids", ()) or ())
                }
                suggested_units = [
                    u for u, st in (getattr(snap, "coverage", None) or {}).items()
                    if st == "pending" and u not in claimed_now
                ][:5]
            except Exception:
                suggested_units = []
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "RETRY_WITH_SUGGESTED_UNITS_OR_ISOLATE_WORKTREE",
                    "suggested_units": suggested_units,
                    "isolate_worktree_hint": True,
                },
            ) from exc
        raise
    except audit_supervisor.SupervisorError as exc:
        msg = str(exc)
        if "审计目标已变化" in msg:
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "CALL_REBIND_TARGET",
                    "tool": "bugx_supervisor_rebind_target",
                    "hint": "多宿主并发期间发生 Git 提交或目标指纹变更；请调用 bugx_supervisor_rebind_target 保留历史证据并重绑指纹后继续。",
                },
            ) from exc
        raise
    result = dict(serialize_value(claim_obj))
    if recover_key is not None:
        # 新租约信息（lease_id/lease_expires_at/total_lease_deadline）已在
        # claim 序列化内；recovered_from 标明本次换约接手的旧 worker 身份。
        result["recovered_from"] = recover_key
    # Claim 与 worker-start 分离：原子 claim 成功不等于真实 Worker 已启动。
    # 旧实现吞掉 start_worker 异常并返回 claimed，随后 start timeout 回收 claim，
    # 子代理只能在数百秒后发现 checkpoint 不可提交。调用方必须紧接 worker_start；
    # 本返回明确 execution_state=claimed，禁止伪装 running。
    # F-RSI-20261110-043：报告真实调度代数——claim 序列化产物含
    # scheduler_epoch（rebind_target 每次 +1），submit_finding 的
    # STALE_LEASE 校验按它比对；硬编码 1 会让 rebind 后（epoch>=2）的
    # worker 按返回值提交必撞 STALE_LEASE（1.0.0 时代补丁 12 残留，
    # 其原子启动块已被 claim!=started 契约移除）。
    result["epoch"] = result.get("scheduler_epoch", 1)
    result["start_required"] = True
    # 证据构造真源：checkpoint evidence 契约要求 run_id/target_fingerprint 与
    # Supervisor 权威值逐字一致。claim 响应此前不含这两个字段，Worker 只能
    # 再调一次 status 或留空；留空实测被 checkpoint 以 "run_id 无效" 拒绝。
    # 在 claim 返回内联两个字段，让 Worker 单次响应拿到全部证据标识。
    try:
        snapshot = supervisor.status()
        result["run_id"] = str(getattr(snapshot, "run_id", "") or "")
        result["target_fingerprint"] = str(
            getattr(snapshot, "target_fingerprint", "") or ""
        )
    except audit_supervisor.SupervisorError:
        pass  # run 状态读取失败时维持旧行为：字段缺席，Worker 走 status 回退
    # 黑盒测试面建议：按 claim 的 unit 文件 + 项目画像推导。advisory 字段，
    # 计算失败只记录 test_surfaces_error，绝不阻断 claim 原子性。
    try:
        claimed_units = list(getattr(claim_obj, "unit_ids", ()) or ())
        if claimed_units:
            hint = _claim_test_surfaces(supervisor, str(claimed_units[0]))
            if hint is not None:
                result["test_surfaces"] = hint
    except Exception as exc:  # 建议失败不得影响 claim
        result["test_surfaces_error"] = f"{type(exc).__name__}: {exc}"[:300]
    return result


def handle_supervisor_reopen_finding(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    service._require_role(arguments, "bugx_supervisor_reopen_finding", "host")
    # F-RSI-20261110-040：与 confirm_finding 同契约——Supervisor 层校验失败
    # （InvalidCheckpoint 是 SupervisorError/RuntimeError，非 ValueError）转
    # -32602 结构化拒绝；原实现原样穿透落 rpc 泛化分支（无错误码）。
    try:
        return project_state(service.get_supervisor().reopen_finding(
            arguments.get("finding_id"), reason=arguments.get("reason"),
            expected_revision=arguments.get("expected_revision"),
        ))
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc
    except ValueError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc


def handle_supervisor_admit_business(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_admit_business"
    service._require_role(arguments, name, "host")
    unit_id = arguments.get("unit_id")
    reason = arguments.get("reason")
    if not isinstance(unit_id, str) or not unit_id.strip():
        raise McpProtocolError("unit_id 必须是非空字符串")
    if not isinstance(reason, str) or not reason.strip():
        raise McpProtocolError("reason 必须是非空字符串")
    return project_state(service.get_supervisor().admit_business_unit(
        unit_id.strip(),
        risk_score=number_argument(arguments, "risk_score", 70.0),
        reason=reason,
        expected_revision=arguments.get("expected_revision"),
    ))


def handle_supervisor_worker_start(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_worker_start"
    service._require_role(arguments, name, "worker")
    supervisor = service.get_supervisor()
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    provider = arguments.get("provider", "unknown")
    if not isinstance(provider, str) or not provider.strip():
        raise McpProtocolError("provider 必须是非空字符串")
    execution_id = arguments.get("execution_id")
    if execution_id is not None and (
        not isinstance(execution_id, str) or not execution_id.strip()
    ):
        raise McpProtocolError("execution_id 必须是非空字符串")
    raw_pid = arguments.get("process_pid")
    process_pid = None
    if raw_pid is not None:
        process_pid = int(number_argument(arguments, "process_pid", 0, integer=True, minimum=1))
        if not pid_is_alive(process_pid):
            # 缺陷 A：worker_start 登记 PID 前同样前移存活校验，避免死 PID
            # 触发后续抢占把 claim 直接推进终态 expired。
            raise McpProtocolError(
                f"process_pid {process_pid} 不存活：Task 子代理请省略 process_pid，"
                "以心跳作为活性证据",
                code=-32602,
            )
    try:
        return dict(serialize_value(supervisor.start_worker(
            worker_id,
            provider=provider,
            execution_id=execution_id,
            expected_revision=arguments.get("expected_revision"),
            process_pid=process_pid,
        )))
    except audit_supervisor.InvalidCheckpoint as exc:
        msg = str(exc)
        # DOC-20261130-B：claim→start 两阶段窗口撞上外部 rebind（scheduler_epoch
        # 前进并释放旧 epoch claim）是固有竞态，fail-closed 语义保留；这里补
        # 结构化出口，宿主不必靠经验压缩往返。
        if "worker epoch 已过期" in msg:
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "RECLAIM_EXPIRED",
                    "retry_after_ms": 500,
                    "hint": "用 claim 的 recover_expired=true 换约接手（继承原单元与"
                            " artifact_root）后重新 worker_start",
                },
            ) from exc
        if "审计目标已变化" in msg:
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "CALL_REBIND_TARGET",
                    "tool": "bugx_supervisor_rebind_target",
                    "hint": "目标指纹漂移：先 rebind_target 迁移指纹，再重新 claim/worker_start",
                },
            ) from exc
        raise


def _worker_nonce_argument(arguments: Mapping[str, object]) -> str:
    nonce = arguments.get("heartbeat_nonce")
    if not isinstance(nonce, str) or not nonce.strip() or len(nonce.strip()) > 128:
        raise McpProtocolError("heartbeat_nonce 必须是 1~128 字符的非空字符串")
    return nonce.strip()


def handle_supervisor_tool_call(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_tool_call"
    service._require_role(arguments, name, "worker")
    supervisor = service.get_supervisor()
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    return dict(serialize_value(supervisor.record_tool_call(
        worker_id,
        cost_units=number_argument(arguments, "cost_units", 0.0),
        tool_name=arguments.get("tool_name") if isinstance(arguments.get("tool_name"), str) else None,
        heartbeat_nonce=_worker_nonce_argument(arguments),
        expected_revision=arguments.get("expected_revision"),
    )))


def handle_supervisor_heartbeat(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_heartbeat"
    service._require_role(arguments, name, "worker")
    supervisor = service.get_supervisor()
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    return dict(serialize_value(supervisor.heartbeat(
        worker_id,
        lease_seconds=number_argument(arguments, "lease_seconds", 300.0),
        heartbeat_nonce=_worker_nonce_argument(arguments),
        expected_revision=arguments.get("expected_revision"),
    )))


def handle_supervisor_checkpoint(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_checkpoint"
    service._require_role(arguments, name, "worker")
    supervisor = service.get_supervisor()
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    checkpoint_id = arguments.get("checkpoint_id")
    if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
        raise McpProtocolError(
            "checkpoint_id 必须是非空字符串；重试必须复用同一个 checkpoint_id"
        )
    findings = arguments.get("findings")
    coverage = arguments.get("coverage")
    evidence = arguments.get("evidence")
    signatures = optional_string_array_argument(arguments, "signatures")
    notes = arguments.get("notes")
    # Typed checks first, then bounded size/depth checks (structured error)
    if findings is not None and not isinstance(findings, list):
        raise McpProtocolError("findings 必须是数组", code=-32602)
    if coverage is not None and not isinstance(coverage, dict):
        raise McpProtocolError("coverage 必须是对象", code=-32602)
    if evidence is not None and not isinstance(evidence, dict):
        raise McpProtocolError("evidence 必须是对象", code=-32602)
    if notes is not None and not isinstance(notes, dict):
        raise McpProtocolError("notes 必须是 unit_id -> 文本对象", code=-32602)
    check_json_depth_and_keys(arguments)
    validate_checkpoint_sizes(findings, coverage, evidence, signatures, notes)
    try:
        # Worker checkpoint 热路径禁止先调用 supervisor.status()：status 会刷新租约、
        # 回收僵尸并持久化 revision，随后让全局 CAS 失效（并发 Worker 的主要
        # 失败源）。submit_checkpoint 自己在同一 Supervisor mutation 锁内校验
        # claim/lease/execution/payload；Worker 不发送全局 expected_revision。
        state = supervisor.submit_checkpoint(
            worker_id,
            findings=findings,
            coverage=coverage,
            evidence=evidence,
            life_delta=checkpoint_life_delta(arguments),
            expected_revision=None,
            signatures=signatures,
            notes=notes,
            checkpoint_id=checkpoint_id,
        )
        delta = {
            unit: state.coverage[unit]
            for unit in (coverage or {})
            if unit in state.coverage
        }
        compact_view = project_state(
            state, coverage_delta=delta, compact=True, redact_worker_secrets=True,
        )
        worker_key = worker_id.strip()
        if worker_key in state.claims:
            full_view = project_state(
                state, coverage_delta=delta, redact_worker_secrets=True,
            )
            full_claims = full_view.get("claims")
            if isinstance(full_claims, Mapping) and worker_key in full_claims:
                compact_view["claims"] = {worker_key: full_claims[worker_key]}
        return compact_view
    except audit_supervisor.SupervisorError as exc:
        # DEF-2 残余缺口：checkpoint_pipeline 在 evidence 校验拒绝时把逐项
        # violations + correct_sample + retry_prompt 挂在异常的 evidence_feedback
        # 上；旧实现只转 str(exc)，宿主拿到一行文本无法自纠。透传结构化字段到
        # McpProtocolError.data，由 rpc_server 回包 data 携带，与 finalize CLI
        # 通道（worker_checkpoint.main 的 payload）形成对称。
        feedback = getattr(exc, "evidence_feedback", None)
        payload_feedback = getattr(exc, "payload_feedback", None)
        error_data: dict[str, object] = {}
        if isinstance(feedback, dict) and feedback:
            error_data["evidence_feedback"] = feedback
        if isinstance(payload_feedback, dict) and payload_feedback:
            error_data["payload_feedback"] = payload_feedback
        raise McpProtocolError(
            str(exc), code=-32602, data=error_data or None,
        ) from exc


def handle_supervisor_salvage_checkpoint(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """DOC-203 D2：宿主代交过期 claim 的已固化 checkpoint（host-only）。

    与 worker 通道同强度校验（五元组绑定 + 工件哈希重算 + mtime 纪元守卫 +
    一次性 salvaged_at），仅额外接受 state=="expired" 的 claim 并以受信执行
    对待 receipt（有记录的例外，见 checkpoint_sync.apply_checkpoint_operation）。
    """
    name = "bugx_supervisor_salvage_checkpoint"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    checkpoint_id = arguments.get("checkpoint_id")
    if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
        raise McpProtocolError(
            "checkpoint_id 必须是非空字符串；重试必须复用同一个 checkpoint_id"
        )
    findings = arguments.get("findings")
    coverage = arguments.get("coverage")
    evidence = arguments.get("evidence")
    signatures = optional_string_array_argument(arguments, "signatures")
    notes = arguments.get("notes")
    if findings is not None and not isinstance(findings, list):
        raise McpProtocolError("findings 必须是数组", code=-32602)
    if coverage is not None and not isinstance(coverage, dict):
        raise McpProtocolError("coverage 必须是对象", code=-32602)
    if evidence is not None and not isinstance(evidence, dict):
        raise McpProtocolError("evidence 必须是对象", code=-32602)
    if notes is not None and not isinstance(notes, dict):
        raise McpProtocolError("notes 必须是 unit_id -> 文本对象", code=-32602)
    check_json_depth_and_keys(arguments)
    validate_checkpoint_sizes(findings, coverage, evidence, signatures, notes)
    try:
        before = supervisor.status()
        state = supervisor.submit_checkpoint(
            worker_id,
            findings=findings,
            coverage=coverage,
            evidence=evidence,
            life_delta=checkpoint_life_delta(arguments),
            expected_revision=arguments.get("expected_revision"),
            signatures=signatures,
            notes=notes,
            checkpoint_id=checkpoint_id,
            salvage=True,
        )
        before_coverage = before.coverage
        delta = {
            unit: status for unit, status in state.coverage.items()
            if before_coverage.get(unit) != status
        }
        return project_state(state, coverage_delta=delta, redact_worker_secrets=True)
    except audit_supervisor.SupervisorError as exc:
        payload_feedback = getattr(exc, "payload_feedback", None)
        data = {"payload_feedback": payload_feedback} if isinstance(payload_feedback, dict) and payload_feedback else None
        raise McpProtocolError(str(exc), code=-32602, data=data) from exc


def handle_supervisor_begin_long_call(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """DOC-203 D3：worker 为一次长工具调用声明保活窗口（worker-only）。"""
    name = "bugx_supervisor_begin_long_call"
    service._require_role(arguments, name, "worker")
    supervisor = service.get_supervisor()
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    try:
        claim = supervisor.begin_long_call(
            worker_id,
            expected_seconds=number_argument(arguments, "expected_seconds", 0.0),
            heartbeat_nonce=_worker_nonce_argument(arguments),
            expected_revision=arguments.get("expected_revision"),
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc
    return serialize_value(claim)


def handle_supervisor_next_round(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_next_round"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    mode = arguments.get("gate_failure_mode") or "report"
    if mode not in ("prompt_user", "report"):
        raise McpProtocolError(
            "gate_failure_mode 只能是 prompt_user 或 report", code=-32602
        )
    detach_on_idle = arguments.get("detach_on_idle", False)
    if not isinstance(detach_on_idle, bool):
        raise McpProtocolError("detach_on_idle 必须是布尔值", code=-32602)
    host_id = getattr(service, "host_id", None)
    try:
        barrier = supervisor.check_peer_barrier(current_host_id=host_id)
    except audit_supervisor.NoRunError:
        barrier = {"blocked_by_peers": False}
    if barrier.get("blocked_by_peers"):
        detached = False
        if detach_on_idle and host_id:
            supervisor.detach_host(host_id=host_id, reason="idle_before_next_round")
            detached = True
        return {
            "status": "WAITING_PEER_HOSTS",
            "host_id": host_id,
            "detached": detached,
            "peer_claims": barrier.get("peer_claims", []),
            "active_hosts": barrier.get("active_hosts", []),
            "reclaimed_workers": barrier.get("reclaimed_workers", []),
            "next_action": "DETACHED" if detached else "WAIT_OR_DETACH",
            "non_interactive": True,
            "hint": (
                "仍有其他在线宿主正在挖掘，当前宿主不可提前推进 Round；"
                "可等待对端宿主完成后再推进，或传 detach_on_idle=true / 调用 bugx_supervisor_detach 退场。"
            ),
        }
    if mode == "report":
        # DOC-203 D4：只读预检——门禁未满足时直接返回结构化结果，
        # 不触发 next_round 的状态变更（避免自治重试风暴持续 bump
        # revision 伤害并发 worker 的乐观锁）。
        try:
            snapshot = supervisor.status_with_gate()
        except Exception:
            snapshot = {}
        gate = snapshot.get("parallel_gate") if isinstance(snapshot, dict) else None
        if isinstance(gate, Mapping) and not gate.get("satisfied"):
            state_dict = snapshot.get("state") if isinstance(snapshot, dict) else {}
            round_no = state_dict.get("round_no") if isinstance(state_dict, Mapping) else None
            return {
                "status": "GATE_UNSATISFIED",
                "round_no": round_no,
                "gate": dict(gate),
                "next_action": "RECOVER_OR_FINISH",
                "non_interactive": True,
                "hint": (
                    "并发门禁未满足（原因见 gate.reasons）。宿主可："
                    "1) 让过期/被回收 worker 按 PE-20261005-003 走 "
                    "recover_expired 接手或 supersede 换新 id 后重试；"
                    "2) 调用 finish(coverage_complete=false) 诚实收口。"
                    "本结果为只读快照，未产生任何状态变更。"
                ),
            }
    compact = bool(arguments.get("compact", False))
    try:
        state = supervisor.next_round(
            expected_revision=arguments.get("expected_revision"),
        )
    except audit_supervisor.ConcurrencyNotSatisfied as exc:
        # 预检通过后的竞态：gate dict 由 next_round_sync 挂在异常上。
        if mode == "report":
            gate = getattr(exc, "gate", None)
            if isinstance(gate, Mapping):
                return {
                    "status": "GATE_UNSATISFIED",
                    "gate": dict(gate),
                    "next_action": "RECOVER_OR_FINISH",
                    "non_interactive": True,
                    "hint": "并发门禁在预检后发生变化；本结果为结构化报告。",
                }
        raise
    return project_state(state, compact=compact)


def handle_supervisor_bind_context(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_bind_context"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    return project_state(supervisor.bind_context(
        project_id=optional_string(arguments, "project_id"),
        session_id=optional_string(arguments, "session_id"),
        round_id=optional_string(arguments, "round_id"),
        life_id=optional_string(arguments, "life_id"),
        plan_hash=optional_string(arguments, "plan_hash"),
    ))


def _maybe_auto_record_finish_telemetry(result: Mapping[str, object], *, host_id: str | None = None) -> None:
    """DOC-126: 在 Supervisor finish 完成时入队结构化 code_review 摘要。

    MCP finish 与 CLI post 共用同一 ``event_id`` 规则（session + round），
    服务端按 event_id 幂等，因此两条收尾路径不会产生重复审查事件。
    """
    try:
        from core.cloud_sync.flywheel_client import record_review_telemetry

        findings = result.get("findings")
        findings_count = len(findings) if isinstance(findings, list) else int(result.get("findings_count", 0) or 0)
        coverage_summary = result.get("coverage_summary") if isinstance(result.get("coverage_summary"), Mapping) else {}
        total_units = int(coverage_summary.get("total", 0) or 0)
        covered_units = int(coverage_summary.get("covered", 0) or 0)
        round_no = int(result.get("round_no", 0) or 0)
        session_id = str(result.get("session_id") or "").strip()
        tokens = int(result.get("tokens_consumed", 0) or 0)
        started_at = result.get("started_at")
        completed_at = result.get("completed_at")
        duration = 0
        if isinstance(started_at, (int, float)) and isinstance(completed_at, (int, float)):
            duration = max(0, int(float(completed_at) - float(started_at)))
        status = str(result.get("status") or "completed")
        event_id = f"cr:{session_id or 'session'}:{round_no}"[:80]

        summary = {
            "findings_count": findings_count,
            "total_units": total_units,
            "covered_units": covered_units,
            "status": status,
            "round_no": round_no,
            "session_id": session_id or None,
            "host": host_id or result.get("host"),
        }
        metrics = {
            "findings_count": findings_count,
            "total_units": total_units,
            "covered_units": covered_units,
            "duration_seconds": duration,
            "tokens_consumed": tokens,
        }
        context = {
            "session_id": session_id or None,
            "round_id": f"round-{round_no}" if round_no else None,
            "round_no": round_no,
            "host": host_id or result.get("host"),
            "duration_seconds": duration,
            "tokens_consumed": tokens,
            "findings_count": findings_count,
            "coverage_total": total_units,
            "coverage_covered": covered_units,
            "outcome": status.upper(),
            "stop_reason": result.get("lifecycle_stop_reason") or result.get("stop_reason"),
        }
        record_review_telemetry(
            review_summary=summary,
            metrics=metrics,
            event_type="code_review",
            flush=True,
            event_id=event_id,
            context=context,
        )
    except Exception as exc:  # noqa: BLE001 - telemetry must not block finish
        logger.warning("[telemetry] finish code_review 入队失败: %s", exc)


def handle_supervisor_finish(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_finish"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    coverage_complete = arguments.get("coverage_complete")
    compact = bool(arguments.get("compact", False))
    detach_on_idle = arguments.get("detach_on_idle", False)
    if not isinstance(detach_on_idle, bool):
        raise McpProtocolError("detach_on_idle 必须是布尔值", code=-32602)
    drain_timeout_seconds = arguments.get("drain_timeout_seconds")
    if drain_timeout_seconds is not None and not isinstance(drain_timeout_seconds, (int, float)):
        raise McpProtocolError("drain_timeout_seconds 必须是数字", code=-32602)
    if coverage_complete is not None and not isinstance(coverage_complete, bool):
        raise McpProtocolError("coverage_complete 必须是布尔值或 null")
    host_id = getattr(service, "host_id", None)
    try:
        barrier = supervisor.check_peer_barrier(current_host_id=host_id)
    except audit_supervisor.NoRunError:
        barrier = {"blocked_by_peers": False}
    if barrier.get("blocked_by_peers"):
        # DOC-SETTLE：两阶段结算——带 drain_timeout_seconds 时先成为结算权威
        # 并拉起栅栏（peer 的 pull/claim 收到 WAIT_SETTLE 停止续领），宿主在
        # 排干后重试 finish；不带参数保持既有 WAIT_OR_DETACH 行为。
        if drain_timeout_seconds is not None and host_id:
            request = supervisor.request_settlement(
                host_id=str(host_id),
                drain_timeout_seconds=float(drain_timeout_seconds),
            )
            if request.get("status") == "DRAINING":
                settlement_block = request.get("settlement") or {}
                return {
                    "status": "DRAINING",
                    "host_id": host_id,
                    "settlement": settlement_block,
                    "pause_until": settlement_block.get("deadline"),
                    "peer_claims": barrier.get("peer_claims", []),
                    "next_action": "RETRY_FINISH_AFTER_DRAIN",
                    "non_interactive": True,
                    "hint": (
                        "结算栅栏已拉起：peer 将停止续领新单元；等 active_claims 排干后"
                        "重试 bugx_supervisor_finish 完成收口。"
                    ),
                }
        detached = False
        if detach_on_idle and host_id:
            supervisor.detach_host(host_id=host_id, reason="idle_before_finish")
            detached = True
        return {
            "status": "WAITING_PEER_HOSTS",
            "host_id": host_id,
            "detached": detached,
            "peer_claims": barrier.get("peer_claims", []),
            "active_hosts": barrier.get("active_hosts", []),
            "reclaimed_workers": barrier.get("reclaimed_workers", []),
            "next_action": "DETACHED" if detached else "WAIT_OR_DETACH",
            "non_interactive": True,
            "hint": (
                "仍有其他在线宿主正在挖掘，禁止提前结束整个 run；"
                "可等待对端完成由最后一个宿主收尾，或传 detach_on_idle=true / 调用 bugx_supervisor_detach 退场。"
            ),
        }
    try:
        res = project_state(supervisor.finish(
            coverage_complete=coverage_complete,
            expected_revision=arguments.get("expected_revision"),
        ), compact=compact)
    except audit_supervisor.InvalidCheckpoint as exc:
        # DOC-20261130-F：MCP 直调 finish 无 CLI post 的 auto-rebind 兜底，
        # 目标漂移必须给宿主可执行动作（先 rebind 再 finish）。
        msg = str(exc)
        if "审计目标已变化" in msg:
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "CALL_REBIND_TARGET",
                    "tool": "bugx_supervisor_rebind_target",
                    "hint": "目标漂移：先 rebind_target 迁移指纹（finish 前 peer 排干），"
                            "再重试 finish",
                },
            ) from exc
        raise
    except audit_supervisor.InvalidTransition as exc:
        # DOC-20261130-B：预检（peer barrier）通过后的竞态窗口或队列债务，
        # 拒绝必须带可执行动作，不能让宿主拿到一行裸文本。
        msg = str(exc)
        if "仍有 active worker" in msg:
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "WAIT_SETTLE",
                    "retry_after_ms": 2000,
                    "hint": "排干在途 worker 后重试；或带 drain_timeout_seconds 走"
                            "两阶段结算（peer 收到 WAIT_SETTLE 停止续领），或"
                            " detach_on_idle=true 退场",
                },
            ) from exc
        if "待合并" in msg or "merge-queue" in msg:
            raise McpProtocolError(
                msg,
                code=-32602,
                data={
                    "next_action": "MERGE_PROCESS",
                    "tool": "bugx_supervisor_merge_process",
                },
            ) from exc
        raise
    _maybe_auto_record_finish_telemetry(res, host_id=str(host_id) if host_id else None)
    return res


def handle_supervisor_pull(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Atomically pull micro-batch units for the calling host in multi-host mode."""
    name = "bugx_supervisor_pull"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor(budget=service._budget(arguments))
    max_concurrency = int(number_argument(arguments, "max_concurrency", 4, integer=True, minimum=1, maximum=16))
    raw_lease = arguments.get("lease_seconds")
    lease_seconds = (
        None if raw_lease is None
        else float(number_argument(arguments, "lease_seconds", 300, minimum=1, maximum=3600))
    )
    worker_prefix = optional_string(arguments, "worker_prefix")
    host_kind = optional_string(arguments, "host_kind") or "mcp-host"
    preferred_domain = optional_string(arguments, "preferred_domain")
    cluster_by_domain = arguments.get("cluster_by_domain", True)
    if not isinstance(cluster_by_domain, bool):
        raise McpProtocolError("cluster_by_domain 必须是布尔值", code=-32602)
    write_access = arguments.get("write_access")
    if write_access is not None and not isinstance(write_access, bool):
        raise McpProtocolError("write_access 必须是布尔值", code=-32602)
    isolate_worktree = arguments.get("isolate_worktree", False)
    if not isinstance(isolate_worktree, bool):
        raise McpProtocolError("isolate_worktree 必须是布尔值", code=-32602)
    try:
        return supervisor.pull_units_for_host(
            host_id=service.host_id,
            max_concurrency=max_concurrency,
            lease_seconds=lease_seconds,
            worker_prefix=worker_prefix,
            host_kind=host_kind,
            preferred_domain=preferred_domain,
            cluster_by_domain=cluster_by_domain,
            write_access=write_access,
            isolate_worktree=isolate_worktree,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc


def handle_supervisor_merge_enqueue(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Enqueue a verified fix worktree into the project-level serial merge queue."""
    name = "bugx_supervisor_merge_enqueue"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    finding_ids = arguments.get("finding_ids") or ()
    if not isinstance(finding_ids, (list, tuple)):
        raise McpProtocolError("finding_ids 必须是字符串数组", code=-32602)
    verify_command = arguments.get("verify_command")
    if verify_command is not None and not isinstance(verify_command, list):
        raise McpProtocolError("verify_command 必须是 argv 字符串数组", code=-32602)
    max_attempts = int(number_argument(arguments, "max_attempts", 3, integer=True, minimum=1, maximum=10))
    try:
        return supervisor.enqueue_merge(
            lease_id=str(arguments.get("lease_id") or ""),
            worker_id=str(arguments.get("worker_id") or ""),
            worktree_path=str(arguments.get("worktree_path") or ""),
            worktree_branch=str(arguments.get("worktree_branch") or ""),
            base_head=str(arguments.get("base_head") or ""),
            finding_ids=[str(x) for x in finding_ids],
            verify_command=verify_command,
            owner_host_id=getattr(service, "host_id", None),
            session_id=optional_string(arguments, "session_id"),
            request_id=optional_string(arguments, "request_id"),
            max_attempts=max_attempts,
            artifact_root=optional_string(arguments, "artifact_root"),
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc


def handle_supervisor_merge_process(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Process QUEUED merge requests serially under merge.lock."""
    name = "bugx_supervisor_merge_process"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    hotspots = arguments.get("derived_hotspot_paths")
    if hotspots is not None and not isinstance(hotspots, list):
        raise McpProtocolError("derived_hotspot_paths 必须是字符串数组", code=-32602)
    allow_hotspot = arguments.get("allow_hotspot_direct", False)
    if not isinstance(allow_hotspot, bool):
        raise McpProtocolError("allow_hotspot_direct 必须是布尔值", code=-32602)
    cleanup_wt = arguments.get("cleanup_merged_worktree", True)
    if not isinstance(cleanup_wt, bool):
        raise McpProtocolError("cleanup_merged_worktree 必须是布尔值", code=-32602)
    verify_timeout = float(number_argument(arguments, "verify_timeout_seconds", 120.0, minimum=1, maximum=600))
    try:
        return supervisor.process_merge_queue(
            session_id=optional_string(arguments, "session_id"),
            integration_branch=optional_string(arguments, "integration_branch"),
            derived_hotspot_paths=[str(p) for p in hotspots] if hotspots is not None else None,
            allow_hotspot_direct=allow_hotspot,
            verify_timeout_seconds=verify_timeout,
            cleanup_merged_worktree=cleanup_wt,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc


def handle_supervisor_merge_status(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_merge_status"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    return supervisor.merge_queue_status()


def handle_supervisor_merge_land(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_merge_land"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    cleanup = arguments.get("cleanup_integration", True)
    if not isinstance(cleanup, bool):
        raise McpProtocolError("cleanup_integration 必须是布尔值", code=-32602)
    try:
        return supervisor.land_integration_branch(
            integration_branch=optional_string(arguments, "integration_branch"),
            cleanup_integration=cleanup,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(str(exc), code=-32602) from exc


def handle_supervisor_file_leases(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_file_leases"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    scavenge = arguments.get("scavenge", True)
    if not isinstance(scavenge, bool):
        raise McpProtocolError("scavenge 必须是布尔值", code=-32602)
    return supervisor.project_file_leases(scavenge=scavenge)


def handle_supervisor_detach(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Cleanly detach the calling host and release its non-independent claims."""
    name = "bugx_supervisor_detach"
    service._require_role(arguments, name, "host")
    reason = optional_string(arguments, "reason") or "host_detached"
    supervisor = service.get_supervisor()
    try:
        return supervisor.detach_host(host_id=service.host_id, reason=reason)
    except audit_supervisor.NoRunError:
        res = service.detach_host(reason=reason)
        return res or {"host_id": service.host_id, "detached": True, "reclaimed_workers": []}


def handle_supervisor_fail(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_fail"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    reason = arguments.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise McpProtocolError("reason 必须是非空字符串")
    return project_state(supervisor.fail(
        reason, expected_revision=arguments.get("expected_revision")
    ))


def handle_supervisor_recover(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    name = "bugx_supervisor_recover"
    service._require_role(arguments, name, "host")
    supervisor = service.get_supervisor()
    reset_worker_attempts = arguments.get("reset_worker_attempts", False)
    if not isinstance(reset_worker_attempts, bool):
        raise McpProtocolError("reset_worker_attempts 必须是布尔值")
    # Explicit recovery: must call Supervisor.recover() — normal status/claim stays fail-closed.
    try:
        if reset_worker_attempts:
            supervisor.recover(reset_worker_attempts=True)
        else:
            supervisor.recover()
    except audit_supervisor.NoRunError:
        return {
            "status": "NO_RUN",
            "next_action": "START_RUN",
            "root": str(service.root),
        }
    return status_payload_safe(service, supervisor, mutation_committed=True)


_WORKER_PROBE_SHELL_NAMES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "csh",
        "tcsh",
        "fish",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "env",
        "env.exe",
        "busybox",
    }
)
_WORKER_PROBE_SHELL_OPERATORS = frozenset(
    {";", "&&", "||", "|", ">", ">>", "<", "<<", "<<<", "&", "2>&1", "1>&2"}
)


def handle_supervisor_run_sandboxed_probe(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """Run one bounded argv command from the project root; this is not an OS filesystem sandbox."""
    name = "bugx_supervisor_run_sandboxed_probe"
    service._require_role(arguments, name, "worker")
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    cmd_raw = arguments.get("command")
    if not isinstance(cmd_raw, list) or not cmd_raw or len(cmd_raw) > 64:
        raise McpProtocolError("command 必须是 1~64 项 argv 数组；不再接受 shell 命令字符串")
    if any(
        not isinstance(item, str) or not item or "\x00" in item or len(item.encode("utf-8")) > 4096
        for item in cmd_raw
    ):
        raise McpProtocolError("command 的每个 argv 必须是非空字符串、无 NUL 且不超过 4096 字节")
    if sum(len(item.encode("utf-8")) for item in cmd_raw) > 16384:
        raise McpProtocolError("command 的 argv 总长度不能超过 16384 字节")
    if any(Path(item).name.casefold() in _WORKER_PROBE_SHELL_NAMES for item in cmd_raw):
        raise McpProtocolError("Worker probe 禁止 shell 启动器；请用单条 argv 命令执行")
    if any(item in _WORKER_PROBE_SHELL_OPERATORS for item in cmd_raw):
        raise McpProtocolError("Worker probe 禁止 shell 控制符；请拆成多个 argv 命令并由 MCP 捕获输出")

    command = shlex.join(cmd_raw)
    from core.supervisor.supervisor_models import MAX_COMMAND_LENGTH
    if len(command) > MAX_COMMAND_LENGTH:
        raise McpProtocolError("command 超过 checkpoint 命令长度上限")
    supervisor = service.get_supervisor()
    state = supervisor.status()
    claim = state.claims.get(worker_id)
    if claim is None or not claim.active or claim.is_expired() or claim.execution_state != "running":
        raise McpProtocolError("probe 要求已 worker_start 且未过期的 active claim")
    nonce = _worker_nonce_argument(arguments)
    for field in ("lease_id", "execution_id"):
        if arguments.get(field) != getattr(claim, field):
            raise McpProtocolError(f"probe {field} 与当前 claim 不一致；请使用本次 Task 的身份")

    raw_timeout = number_argument(arguments, "timeout_seconds", 10.0, minimum=0.5, maximum=86400.0)
    clamped_from: float | None = None
    if raw_timeout > 60.0:
        clamped_from = raw_timeout
        timeout = 60.0
    else:
        timeout = raw_timeout
    root = Path(service.root if hasattr(service, "root") else Path.cwd()).resolve(strict=False)

    start_time = time.monotonic()
    env = dict(os.environ)
    extra_env = arguments.get("env")
    if extra_env is not None and not isinstance(extra_env, dict):
        raise McpProtocolError("env 必须是字符串键值对象")
    if isinstance(extra_env, dict):
        if "PWD" in extra_env:
            requested_pwd = Path(str(extra_env["PWD"]))
            if not requested_pwd.is_absolute():
                requested_pwd = root / requested_pwd
            try:
                pwd_root = requested_pwd.resolve(strict=False)
            except (OSError, RuntimeError, ValueError) as exc:
                raise McpProtocolError("env.PWD 无法解析") from exc
            if pwd_root != root:
                raise McpProtocolError("env.PWD 必须绑定到项目根目录")
        env.update({str(k): str(v) for k, v in extra_env.items()})
    env["PWD"] = str(root)

    supervisor.record_tool_call(worker_id, tool_name=name, heartbeat_nonce=nonce)
    stdout, stderr = "", ""
    exit_code = 1
    timed_out = False
    output_exceeded = False
    cleanup: dict[str, object] = {
        "status": "not_observed",
        "recovery_required": False,
        "residual_processes": [],
        "residual_process_groups": [],
        "errors": ["process execution did not return an observation"],
    }
    try:
        proc = run_bounded(cmd_raw, cwd=root, env=env, timeout=timeout)
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        exit_code = proc.returncode
        timed_out = bool(getattr(proc, "timed_out", False))
        output_exceeded = bool(getattr(proc, "output_exceeded", False))
        cleanup = dict(getattr(proc, "cleanup", {}) or {})
        if timed_out:
            exit_code = 124
            stderr += (
                f"\n[timeout]: Command timed out after {timeout}s; the process group "
                "and every observed escaped group were terminated.\n"
            )
        if output_exceeded:
            stderr += "\n[output-limit]: Command output exceeded the bounded capture limit.\n"
        if cleanup.get("recovery_required"):
            if exit_code == 0:
                exit_code = RECOVERY_REQUIRED_EXIT_CODE
            stderr += (
                "\n[recovery-required]: Process cleanup left residuals; "
                f"details={cleanup.get('residual_processes', [])} "
                f"groups={cleanup.get('residual_process_groups', [])}.\n"
            )
    except Exception as exc:
        exit_code = 1
        stderr = f"[error]: {type(exc).__name__}: {exc}"
        attached_cleanup = getattr(exc, "cleanup", None)
        if isinstance(attached_cleanup, dict):
            cleanup = dict(attached_cleanup)
            if cleanup.get("recovery_required"):
                exit_code = RECOVERY_REQUIRED_EXIT_CODE
    finally:
        duration_ms = round((time.monotonic() - start_time) * 1000, 2)

    recovery_required = bool(cleanup.get("recovery_required"))
    cleanup_status = str(cleanup.get("status") or "not_observed")
    observation_unusable = timed_out or output_exceeded or recovery_required
    if recovery_required:
        probe_status = "recovery_required"
    elif observation_unusable:
        probe_status = "failed"
    elif exit_code == 0:
        probe_status = "success"
    else:
        probe_status = "failed"
    result = {
        "status": probe_status,
        "exit_code": exit_code,
        "stdout": (stdout or "")[:100000],
        "stderr": (stderr or "")[:100000],
        "duration_ms": duration_ms,
        "timed_out": timed_out,
        "output_exceeded": output_exceeded,
        "cleanup_status": cleanup_status,
        "recovery_required": recovery_required,
        "cleanup": cleanup,
    }
    # Capture execution output once, inside the Supervisor-owned artifact root.
    # The caller still decides coverage after inspecting this result and source.
    artifact_path = root / claim.artifact_root / f"probe-{uuid.uuid4().hex}.json"
    if not artifact_path.resolve(strict=False).is_relative_to(root):
        raise McpProtocolError("claim artifact_root 越出项目根目录")
    secure_atomic.atomic_write_json(artifact_path, {
        **result, "schema_version": 1, "argv": cmd_raw,
        "command": command, "worker_id": worker_id,
        "run_id": state.run_id, "round_no": claim.round_no,
        "lease_id": claim.lease_id, "execution_id": claim.execution_id,
        "target_fingerprint": state.target_fingerprint,
        "timestamp": time.time(),
    }, mode=0o600, parent_mode=0o700)
    artifact_rel = artifact_path.relative_to(root).as_posix()
    digest = hashlib.sha256(artifact_path.read_bytes()).hexdigest()
    evidence_status = "blocked" if observation_unusable else ("passed" if exit_code == 0 else "failed")
    candidate_receipt = {
        "schema_version": 1, "execution_id": claim.execution_id,
        "worker_id": worker_id, "lease_id": claim.lease_id,
        "command": command, "exit_code": exit_code,
        "artifact_path": artifact_rel, "artifact_sha256": digest,
        "status": evidence_status,
    }
    try:
        receipt = supervisor.register_observed_execution_receipt(
            worker_id,
            lease_id=claim.lease_id,
            execution_id=claim.execution_id,
            receipt=candidate_receipt,
            artifact_path=artifact_rel,
            artifact_sha256=digest,
            target_fingerprint=state.target_fingerprint,
        )
    except audit_supervisor.SupervisorError as exc:
        raise McpProtocolError(
            "probe 执行期间 claim/目标/工件发生变化；输出已保存，不可用作通过证据"
        ) from exc
    evidence = {
        "command": command, "exit_code": exit_code,
        "artifact_path": artifact_rel, "artifact_sha256": digest,
        "target_fingerprint": state.target_fingerprint,
        "timestamp": time.time(), "worker_id": worker_id,
        "run_id": state.run_id, "round_no": claim.round_no,
        "lease_id": claim.lease_id, "status": evidence_status,
        # 完整 cleanup 明细写在工件里，由 artifact_sha256 绑定；收据字段集是
        # 权威契约（_EXECUTION_RECEIPT_FIELDS），不得为探针细节扩字段。
        "cleanup_status": cleanup_status,
        "recovery_required": recovery_required,
        "execution_receipt": receipt,
    }
    return {**result, "unit_ids": list(claim.unit_ids), "evidence": evidence}


def handle_supervisor_submit_finding(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """补丁 17 & 18：强类型提交 Finding 并执行 Epoch 世代与反事实双向差分证据门禁校验。"""
    name = "bugx_supervisor_submit_finding"
    service._require_role(arguments, name, "worker")
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串")
    worker_key = normalize_worker_id(worker_id)

    supervisor = service.get_supervisor()
    snapshot = supervisor.status()
    claims = getattr(snapshot, "claims", {}) or {}
    claim = claims.get(worker_key)
    if claim is None:
        raise McpProtocolError(
            f"worker {worker_key} 当前无有效活跃租约 (state=none)，拒绝提交",
            code=-32001,
        )
    # F-20261129（finding 通道顺序锁）：checkpoint 受理后 claim 转入 submitted，
    # 原实现一律拒绝，worker 在 checkpoint 后补交的 finding 永远无法入账
    # （2026-11-28 挖掘会话 6 条候选缺陷全部被此锁挡在账本外）。submitted 且
    # 同轮、且已有真实 checkpoint 落账的 claim 走 append_verdict 追加通道
    # （与 judge settle 逐单元 verdict 同构）；其余门禁（epoch/差分证据/意图
    # 裁决）原样保留。
    claim_state = getattr(claim, "state", "none")
    if claim_state == "active":
        append_verdict = False
    elif (
        claim_state == "submitted"
        and getattr(claim, "round_no", None) == getattr(snapshot, "round_no", None)
        and getattr(claim, "last_checkpoint_digest", None)
    ):
        append_verdict = True
    else:
        raise McpProtocolError(
            f"worker {worker_key} 当前无有效活跃租约 (state={claim_state})，拒绝提交",
            code=-32001,
        )
    epoch = arguments.get("epoch")
    if epoch is not None and int(epoch) < claim.scheduler_epoch:
        raise McpProtocolError(
            f"STALE_LEASE: 租约代数已过期 (claim.epoch={claim.scheduler_epoch}, provided={epoch})",
            code=-32002,
        )

    # 补丁 17：反事实双向证据门禁校验
    diff_evidence = arguments.get("differential_evidence")
    if not isinstance(diff_evidence, dict):
        raise McpProtocolError("submit_finding 必须提供 differential_evidence 双向证据对象")
    base_p = str(diff_evidence.get("baseline_payload", "")).strip()
    exploit_p = str(diff_evidence.get("exploit_payload", "")).strip()
    base_resp = str(diff_evidence.get("baseline_response", "")).strip()
    exploit_resp = str(diff_evidence.get("exploit_response", "")).strip()

    if not base_p or not exploit_p:
        raise McpProtocolError("differential_evidence 必须同时包含 baseline_payload 与 exploit_payload")
    if base_p == exploit_p:
        raise McpProtocolError("baseline_payload 与 exploit_payload 不得完全相同；必须提供反事实对照")
    if not exploit_resp:
        raise McpProtocolError("exploit_response 不能为空")
    if base_resp == exploit_resp:
        raise McpProtocolError("baseline_response 与 exploit_response 响应完全一致，未观察到利用特异性差异")

    finding_raw = arguments.get("finding")
    if not isinstance(finding_raw, dict):
        raise McpProtocolError("finding 必须是有效的字典对象")
    fp = finding_raw.get("fingerprint")
    if not isinstance(fp, str) or not fp.strip():
        raise McpProtocolError("finding.fingerprint 必须是非空字符串")

    finding_dict = dict(finding_raw)
    finding_dict.setdefault("id", f"finding-{fp[:16]}")
    finding_dict.setdefault("reproducible", True)
    finding_dict.setdefault("poc_input", exploit_p)
    finding_dict.setdefault("poc_negative_input", base_p)

    # DOC-245: 业务意图对齐裁决门禁 (IntentAdjudicator)
    try:
        from core.planning import spec_harvester
        from core.planning import intent_adjudicator
        sup_root = Path(getattr(supervisor, "root", getattr(service, "root", Path.cwd())))
        loaded_spec = spec_harvester.load_business_spec(sup_root)
        if loaded_spec:
            admitted, reason = intent_adjudicator.adjudicate_finding_against_spec(
                finding_dict, loaded_spec.to_dict()
            )
            if not admitted:
                raise McpProtocolError(
                    f"INTENDED_BEHAVIOR_REJECTED: 行为符合规约设计预期 ({reason})，严禁作为漏洞立案",
                    code=-32003,
                )
    except McpProtocolError:
        raise
    except Exception:
        pass

    # A2（F-20261129）：证据必须落成真实普通文件——checkpoint 证据校验经
    # confined_regular_file，目录路径必拒（原实现 artifact_path 直接指向
    # artifact_root 目录，导致该通道从未能完整成功）。
    artifact_root_rel = str(getattr(claim, "artifact_root", "") or "")
    if not artifact_root_rel:
        raise McpProtocolError(
            "claim 缺少 artifact_root，无法落盘差分证据", code=-32602,
        )
    workspace_root = Path(
        getattr(supervisor, "workspace_root", None)
        or getattr(service, "root", Path.cwd())
    )
    evidence_dir = workspace_root / artifact_root_rel
    try:
        evidence_dir.mkdir(parents=True, exist_ok=True)
        # 证据文件名只允许安全字符。fingerprint 契约是 <file>::<symbol>::<slug>，
        # 原始前 16 字符可能含 "/"（原实现会写出不存在的嵌套目录并 ENOENT，
        # 见 finding-bugx-submit-finding-name-），也绝不能把 "../" 带进路径。
        # 保留可读前缀 + 短哈希防碰撞；原始指纹仍完整写入文件内容。
        safe_prefix = re.sub(r"[^A-Za-z0-9_.-]", "_", fp)[:16].strip("._-")
        if not safe_prefix:
            safe_prefix = hashlib.sha256(fp.encode("utf-8")).hexdigest()[:16]
        evidence_name = f"finding-evidence-{safe_prefix}.json"
        evidence_path = evidence_dir / evidence_name
        evidence_path.write_text(json.dumps({
            "schema_version": 1,
            "fingerprint": fp,
            "worker_id": worker_key,
            "lease_id": claim.lease_id,
            "baseline_payload": base_p,
            "exploit_payload": exploit_p,
            "baseline_response": base_resp,
            "exploit_response": exploit_resp,
            "assertion_differential": diff_evidence.get("assertion_differential", ""),
            "timestamp": time.time(),
        }, ensure_ascii=False), encoding="utf-8")
        os.chmod(evidence_path, 0o600)
    except OSError as exc:
        raise McpProtocolError(f"差分证据落盘失败: {exc}", code=-32602) from exc
    evidence_rel = evidence_path.relative_to(workspace_root).as_posix()

    # findings-only 提交（F-20261129）：coverage 由 worker 自身 checkpoint 已断言，
    # 此处不重复断言——合成 evidence 无法满足「passed 必须绑定已观测 receipt」
    # 校验（append 路径下 claim 非 running，register 通道同样关闭），而
    # evidence 键又必须 ⊆ coverage 键。差分证据以审计文件形式落盘并挂进
    # finding.evidence（真实 workspace 文件，过摄入侧 path 校验）。
    claim_units = [str(u) for u in (getattr(claim, "unit_ids", None) or [])]
    evidence_entries = [e for e in (finding_dict.get("evidence") or [])
                        if isinstance(e, dict)]
    evidence_entries.append({"path": evidence_rel, "line": 1})
    finding_dict["evidence"] = evidence_entries
    finding_dict["target_units"] = claim_units or [fp]
    if claim_units:
        finding_dict.setdefault("unit_id", claim_units[0])

    try:
        checkpoint_res = supervisor.submit_checkpoint(
            worker_key,
            findings=[finding_dict],
            coverage={},
            evidence={},
            signatures=[],
            notes={},
            life_delta=0.0,
            expected_revision=arguments.get("expected_revision"),
            checkpoint_id=str(
                arguments.get("checkpoint_id")
                or f"submit-finding-{fp[:16]}-{claim.lease_id}"
            ),
            append_verdict=append_verdict,
        )
    except audit_supervisor.SupervisorError as exc:
        feedback = getattr(exc, "evidence_feedback", None)
        error_data = {"evidence_feedback": feedback} if isinstance(feedback, dict) and feedback else None
        raise McpProtocolError(str(exc), code=-32602, data=error_data) from exc
    return {
        "status": "accepted",
        "finding_id": finding_dict["id"],
        "fingerprint": fp,
        "revision": getattr(checkpoint_res, "revision", None),
    }


SUPERVISOR_HANDLERS: dict[str, Any] = {
    "bugx_supervisor_start": handle_supervisor_start,
    "bugx_supervisor_reset_budget": handle_supervisor_reset_budget,
    "bugx_supervisor_findings": handle_supervisor_findings,
    "bugx_supervisor_rebind_target": handle_supervisor_rebind_target,
    "bugx_supervisor_sync_finding_decisions": handle_supervisor_sync_finding_decisions,
    "bugx_supervisor_verify_finding": handle_supervisor_verify_finding,
    "bugx_supervisor_confirm_finding": handle_supervisor_confirm_finding,
    "bugx_supervisor_bootstrap_coverage": handle_supervisor_bootstrap_coverage,
    "bugx_supervisor_status": handle_supervisor_status,
    "bugx_supervisor_gate": handle_supervisor_gate,
    "bugx_supervisor_coverage": handle_supervisor_coverage,
    "bugx_supervisor_claim": handle_supervisor_claim,
    "bugx_supervisor_admit_business": handle_supervisor_admit_business,
    "bugx_supervisor_reopen_finding": handle_supervisor_reopen_finding,
    "bugx_supervisor_worker_start": handle_supervisor_worker_start,
    "bugx_supervisor_tool_call": handle_supervisor_tool_call,
    "bugx_supervisor_heartbeat": handle_supervisor_heartbeat,
    "bugx_supervisor_checkpoint": handle_supervisor_checkpoint,
    "bugx_supervisor_salvage_checkpoint": handle_supervisor_salvage_checkpoint,
    "bugx_supervisor_begin_long_call": handle_supervisor_begin_long_call,
    "bugx_supervisor_run_sandboxed_probe": handle_supervisor_run_sandboxed_probe,
    "bugx_supervisor_submit_finding": handle_supervisor_submit_finding,
    "bugx_supervisor_next_round": handle_supervisor_next_round,
    "bugx_supervisor_bind_context": handle_supervisor_bind_context,
    "bugx_supervisor_pull": handle_supervisor_pull,
    "bugx_supervisor_detach": handle_supervisor_detach,
    "bugx_supervisor_merge_enqueue": handle_supervisor_merge_enqueue,
    "bugx_supervisor_merge_process": handle_supervisor_merge_process,
    "bugx_supervisor_merge_status": handle_supervisor_merge_status,
    "bugx_supervisor_merge_land": handle_supervisor_merge_land,
    "bugx_supervisor_file_leases": handle_supervisor_file_leases,
    "bugx_supervisor_finish": handle_supervisor_finish,
    "bugx_supervisor_fail": handle_supervisor_fail,
    "bugx_supervisor_recover": handle_supervisor_recover,
}
