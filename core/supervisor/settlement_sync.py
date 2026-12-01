#!/usr/bin/env python3
"""结算栅栏（settlement barrier）：多宿主共享 Round 的单一结算权威。

挖掘层保持多写者并行（claim/heartbeat/checkpoint 原样）；进入结算排干
（``phase=draining``）后：

- ``claim``/``pull`` 停止签发**新**租约（在途 checkpoint/heartbeat/long_call
  完全不受影响，活性与证据完整性保留）；
- 结算权威唯一：``owner_host_id + epoch``，第二个发起结算的宿主得到结构化
  ``SETTLE_IN_PROGRESS``，杜绝多端各自收口；
- ``deadline`` 过期后栅栏自动失效，接管者以 ``epoch+1`` 重新请求，
  owner 崩溃不会把共享 Round 锁死。

状态保存在 ``RunState.settlement``（None = idle），事件落 hash 链可审计：
``settlement_requested / settlement_completed / settlement_aborted``。
"""

from __future__ import annotations

import math
import time
from typing import Any

PHASE_DRAINING = "draining"
PHASE_SETTLING = "settling"
PHASE_SETTLED = "settled"
PHASE_ABORTED = "aborted"
ACTIVE_PHASES = (PHASE_DRAINING, PHASE_SETTLING)
# claim 拒绝错误前缀；MCP handler 按该前缀映射 data.next_action=WAIT_SETTLE。
SETTLEMENT_ERROR_PREFIX = "SETTLEMENT_DRAINING"
DEFAULT_DRAIN_TIMEOUT_SECONDS = 600.0
MIN_DRAIN_TIMEOUT_SECONDS = 30.0
MAX_DRAIN_TIMEOUT_SECONDS = 3700.0


def barrier_active(state: Any, now: float | None = None) -> bool:
    """栅栏是否生效；deadline 过期自动失效（owner 崩溃不死锁）。"""
    block = getattr(state, "settlement", None)
    if not isinstance(block, dict) or block.get("phase") != PHASE_DRAINING:
        return False
    current = time.time() if now is None else float(now)
    try:
        return float(block.get("deadline") or 0.0) > current
    except (TypeError, ValueError):
        return False


def settlement_snapshot(state: Any) -> dict[str, Any] | None:
    block = getattr(state, "settlement", None)
    return dict(block) if isinstance(block, dict) else None


def _max_remaining_lease(state: Any, now: float) -> float:
    """在途租约的最长剩余时间：drain deadline 必须让它们自然跑完。"""
    remaining = 0.0
    for claim in (getattr(state, "active_claims", None) or {}).values():
        expires = getattr(claim, "lease_expires_at", None)
        if expires is None:
            continue
        try:
            remaining = max(remaining, float(expires) - now)
        except (TypeError, ValueError):
            continue
    return max(remaining, 0.0)


def _clamp_timeout(value: float | None) -> float:
    try:
        timeout = float(value) if value is not None else DEFAULT_DRAIN_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        timeout = DEFAULT_DRAIN_TIMEOUT_SECONDS
    if not math.isfinite(timeout):
        timeout = DEFAULT_DRAIN_TIMEOUT_SECONDS
    return min(max(timeout, MIN_DRAIN_TIMEOUT_SECONDS), MAX_DRAIN_TIMEOUT_SECONDS)


def request_settlement(
    supervisor: Any,
    *,
    host_id: str,
    drain_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """请求成为结算权威；他人在排干且未过期时返回 ``SETTLE_IN_PROGRESS``。

    deadline = now + max(drain_timeout, 最长在途租约剩余 + 30s)：先让在途
    工作自然跑完，再受调用方 timeout（封顶 3700s）约束。
    """
    owner = str(host_id or "").strip()
    if not owner:
        raise ValueError("host_id 不能为空")
    timeout = _clamp_timeout(drain_timeout_seconds)
    result: dict[str, Any] = {"status": "DRAINING", "changed": True}

    def operation(state: Any, now: float) -> Any:
        current = getattr(state, "settlement", None)
        if isinstance(current, dict) and current.get("phase") == PHASE_DRAINING:
            try:
                deadline = float(current.get("deadline") or 0.0)
            except (TypeError, ValueError):
                deadline = 0.0
            current_owner = str(current.get("owner_host_id") or "")
            if deadline > now and current_owner != owner:
                result["status"] = "SETTLE_IN_PROGRESS"
                result["changed"] = False
                result["settlement"] = dict(current)
                return state
        remaining = _max_remaining_lease(state, now)
        epoch = int((current or {}).get("epoch") or 0) + 1
        takeover = bool(current.get("phase") == PHASE_DRAINING) if isinstance(current, dict) else False
        deadline = now + max(timeout, remaining + 30.0)
        state.settlement = {
            "phase": PHASE_DRAINING,
            "owner_host_id": owner,
            "epoch": epoch,
            "requested_at": now,
            "deadline": deadline,
        }
        supervisor._append_event(
            state, "settlement_requested", now,
            owner_host_id=owner, epoch=epoch, deadline=deadline,
            drain_timeout_seconds=timeout, takeover=takeover,
        )
        result["settlement"] = dict(state.settlement)
        return state

    supervisor._mutate(operation)
    if result["changed"]:
        fresh = settlement_snapshot(supervisor.status())
        if fresh is not None:
            result["settlement"] = fresh
    return result


def release_settlement(
    supervisor: Any,
    *,
    host_id: str,
    completed: bool,
    reason: str = "",
) -> dict[str, Any] | None:
    """owner 退出时释放栅栏：成功结算→settled；失败/放弃→aborted（peer 恢复领单）。"""
    owner = str(host_id or "").strip()
    if not owner:
        return None
    result: dict[str, Any] | None = None

    def operation(state: Any, now: float) -> Any:
        nonlocal result
        block = getattr(state, "settlement", None)
        if not isinstance(block, dict) or str(block.get("owner_host_id") or "") != owner:
            return state
        if block.get("phase") not in ACTIVE_PHASES:
            return state
        released = dict(block)
        released["phase"] = PHASE_SETTLED if completed else PHASE_ABORTED
        state.settlement = released
        supervisor._append_event(
            state,
            "settlement_completed" if completed else "settlement_aborted",
            now, owner_host_id=owner, reason=str(reason or ""),
        )
        result = dict(released)
        return state

    supervisor._mutate(operation)
    return result


def mark_settled(supervisor: Any, state: Any, now: float) -> None:
    """finish 落终态时的结算收口（幂等：仅 active 相位触发一次）。"""
    block = getattr(state, "settlement", None)
    if not isinstance(block, dict) or block.get("phase") not in ACTIVE_PHASES:
        return
    completed = dict(block)
    completed["phase"] = PHASE_SETTLED
    state.settlement = completed
    supervisor._append_event(
        state, "settlement_completed", now,
        owner_host_id=str(block.get("owner_host_id") or ""),
    )
