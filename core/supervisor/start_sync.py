#!/usr/bin/env python3
"""Supervisor 新 run 的状态创建与 ``run_started`` 事件编排边界。

输入校验、锁和持久化仍由 ``audit_supervisor.Supervisor`` 负责；本模块只
组合已经校验的启动参数，避免生命周期创建逻辑与 Supervisor 门面耦合。
"""

from __future__ import annotations

import hashlib
import json

import uuid
from typing import Any, Callable, Sequence

from core.supervisor_types.target_fingerprint import (
    git_tree_oid,
    manifest_units_digest,
)

from .supervisor_models import (
    COVERAGE_PENDING,
    InvalidCheckpoint,
    InvalidTransition,
    RunState,
    Status,
    target_identity,
)


def create_run(
    supervisor: Any,
    now: float,
    *,
    score: float,
    units: Sequence[str],
    run_id: str | None,
    project_id: str | None,
    session_id: str | None,
    round_id: str | None,
    life_id: str | None,
    plan_hash: str | None,
    life_kind: str,
    workspace_fingerprint: Callable[[Any], str],
) -> RunState:
    """Create one validated run state and append its start event."""
    from core.supervisor import lifecycle_state

    if lifecycle_state.is_terminal(lifecycle_state.path_for(supervisor.state_path)):
        raise InvalidTransition("lifecycle 已封存，禁止创建新 run")
    identifier = run_id or f"run-{uuid.uuid4().hex}"
    if not identifier.strip():
        raise InvalidCheckpoint("run_id 不能为空")
    supervisor.target_fingerprint = workspace_fingerprint(supervisor.workspace_root)
    target_id = target_identity(supervisor.workspace_root)
    initial_coverage = {unit.strip(): COVERAGE_PENDING for unit in units}
    try:
        from .shared_coverage import load_valid_shared_coverage

        shared = load_valid_shared_coverage(
            supervisor.workspace_root,
            current_fingerprint=supervisor.target_fingerprint,
            candidate_units=initial_coverage.keys(),
            state_path=supervisor.state_path,
        )
        for unit, shared_status in shared.items():
            if unit in initial_coverage:
                initial_coverage[unit] = shared_status
    except Exception:
        pass
    state = RunState(
        run_id=identifier,
        status=Status.RUNNING,
        round_no=1,
        life_score=float(score),
        budget=supervisor._configured_budget,
        life_kind=life_kind,
        started_at=now,
        budget_started_at=now,
        round_started_at=now,
        coverage=initial_coverage,
        project_id=project_id,
        session_id=session_id,
        round_id=round_id,
        life_id=life_id,
        plan_hash=plan_hash,
        target_fingerprint=supervisor.target_fingerprint,
        dirty=True,
    )
    supervisor._append_event(
        state, "run_started", now, run_id=identifier,
        budget=state.budget.to_dict(),
        coverage_units_count=len(state.coverage),
        coverage_units_sha256=hashlib.sha256(
            json.dumps(sorted(state.coverage), ensure_ascii=False).encode("utf-8")
        ).hexdigest(),
        life_score=state.life_score,
        require_parallel=state.budget.require_parallel,
        serial_reason=state.budget.serial_reason,
        require_confirmation=state.budget.require_confirmation,
        project_id=project_id,
        session_id=session_id,
        round_id=round_id,
        life_id=life_id,
        life_kind=life_kind,
        plan_hash=plan_hash,
        target_fingerprint=supervisor.target_fingerprint,
    )
    supervisor._append_event(
        state,
        "target_fingerprint_bound",
        now,
        target_fingerprint=supervisor.target_fingerprint,
        target_identity=target_id,
        git_tree_oid=git_tree_oid(supervisor.workspace_root),
        manifest_digest=manifest_units_digest(supervisor.workspace_root),
    )
    return state


__all__ = ["create_run"]
