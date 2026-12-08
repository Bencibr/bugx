"""过程态实时快照 (Live Run Progress Snapshot)。

`bugx report serve` 的历史缺陷：控制台只渲染终态报告，审计运行期间页面全是
0 / NOT-EXERCISED，用户无法区分「正在跑 / 卡死 / 无数据」。本模块把 Supervisor
运行态里的**已有**过程数据聚合成只读快照，供 `?view=live` 展示。

边界（与报告终态严格分离）：

* 只读：不取 Supervisor 锁、不调用 ``Supervisor.status()``（会 refresh/persist）、
  不写 fence、不修快照。读取走 ``StateStore.read_primary(migrate_legacy_fence=False)``，
  coverage 由 StateStore 按 revision 与 ``supervisor.json.coverage.json`` 配对合并。
* 不新增数据源：只读 ``supervisor.json`` / ``.coverage.json`` / ``.summary`` /
  lifecycle ``state.json``；不读 ``supervisor-perf.jsonl`` 正文。
* 不输出源码正文、PoC、日志正文、finding 标题/描述、claim 秘密字段或绝对路径；
  只输出状态、计数、时间、unit 标识与固定原因码。
* 口径复用 ``core.supervisor.observability.summarize_coverage``，不另造覆盖率定义。

增量：``since_revision`` 命中 ``supervisor.json.summary`` 的 revision 时直接返回
``changed=false``，不解析可能达到 MB 级的 coverage sidecar。
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

LIVE_SCHEMA = "bugx-live-progress/1"

#: Supervisor 中表示「本轮已冻结」的状态。``BUDGET_EXHAUSTED`` 可被 reset_budget
#: 恢复，刻意不在其中（生命周期 ``state.json`` 的 terminal 另行判定）。
TERMINAL_STATUSES = frozenset({"COMPLETE", "FAILED", "INCOMPLETE"})

#: checkpoint 时间线只接受这几类事件；其余事件可能夹带路径/备注/大字段。
CHECKPOINT_EVENT_TYPES = frozenset({
    "checkpoint_submitted",
    "checkpoint_salvaged_by_host",
    "graph_checkpoint_submitted",
})

#: 「最近动作」跳过的心跳/通道噪声，避免把 mcp_channel_self_retired 当阶段。
_SKIP_ACTIVITY_TYPES = frozenset({
    "mcp_channel_self_retired",
    "worker_heartbeat",
    "worker_execution_observed",
    "tool_call_recorded",
    "stale_epoch_rejected",
})

_CLAIM_STATES = ("active", "submitted", "expired", "released", "superseded")
_SEVERITIES = ("critical", "high", "medium", "low", "info")
_STATUS_SORT_ORDER = {
    "pending": 0,
    "blocked": 1,
    "unverified": 2,
    "partial": 3,
    "stale": 4,
    "corrupted": 5,
    "covered": 6,
    "not_applicable": 7,
    "removed": 8,
    "superseded": 9,
}

#: 同一 state 的 1 秒读缓存；并发请求串行构建，避免多标签页重复解析大 sidecar。
_CACHE_TTL_SECONDS = 1.0
_CACHE_MAX_ENTRIES = 2
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


def _safe_text(value: object, limit: int = 256) -> str:
    """去掉控制字符并按长度截断；只用于标识/状态，不承载正文。"""
    text = "" if value is None else str(value)
    text = "".join(char for char in text if ord(char) >= 32)
    return text[:limit]


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _iso(ts: float) -> str:
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def _ratio(used: float, limit: float) -> float | None:
    if limit <= 0:
        return None
    return round(used / limit, 4)


def empty_snapshot(reason: str, *, since_revision: int | None = None) -> dict[str, Any]:
    """无运行态/不可读时的显式空态；绝不回退成一份全 0 的报告。"""
    return {
        "schema": LIVE_SCHEMA,
        "generated_at": round(time.time(), 3),
        "changed": True,
        "revision": 0,
        "since_revision": since_revision,
        "empty": True,
        "degraded": False,
        "reason": _safe_text(reason, 64) or "NO_SUPERVISOR_RUN",
        "run": None,
        "coverage": None,
        "workers": None,
        "findings": None,
        "budget": None,
        "blockers": [],
    }


def _empty_coverage_page(reason: str, *, since_revision: int | None = None) -> dict[str, Any]:
    payload = empty_snapshot(reason, since_revision=since_revision)
    payload.update({
        "total": 0,
        "offset": 0,
        "limit": 0,
        "has_more": False,
        "units": [],
    })
    return payload


def _resolve_state_path(root: Path) -> tuple[Path | None, str]:
    """按 ``current.json`` 解析当前 lifecycle；缺失时回退最新 mtime 快照。"""
    dot_bugx = root / ".bugx"
    if not dot_bugx.is_dir():
        return None, "NO_PROJECT_STATE"
    try:
        from core import bugx_paths

        scope = bugx_paths.scope(root)
        primary = scope.supervisor
        if primary.is_file() or primary.with_name(primary.name + ".bak").is_file():
            return primary, ""
    except Exception:
        # current.json 缺失/损坏时继续走只读扫描；不把异常文本带给 Web。
        pass

    pollings = dot_bugx / "pollings"
    if not pollings.is_dir():
        return None, "NO_SUPERVISOR_RUN"
    best: tuple[float, Path] | None = None
    try:
        candidates = list(pollings.glob("*/lifecycles/*/state/supervisor.json"))
    except OSError:
        candidates = []
    for candidate in candidates:
        try:
            stamp = candidate.stat().st_mtime
        except OSError:
            continue
        if best is None or stamp > best[0]:
            best = (stamp, candidate)
    if best is not None:
        return best[1], ""
    return None, "NO_SUPERVISOR_RUN"


def _read_summary(state_path: Path) -> dict[str, Any] | None:
    path = state_path.with_name(state_path.name + ".summary")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    revision = _as_int(payload.get("revision"), -1)
    if revision < 0:
        return None
    return {
        "revision": revision,
        "status": _safe_text(payload.get("status"), 64),
        "ts": _as_float(payload.get("ts"), 0.0),
    }


def _read_revision_fence(state_path: Path) -> int | None:
    path = state_path.with_name(state_path.name + ".revision")
    try:
        text = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    return int(text) if text.isdigit() else None


def _stat_pair(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return 0, 0


def _lifecycle_info(state_path: Path) -> tuple[bool, str, str]:
    """返回 (terminal, outcome, state)；文件损坏时只标记 UNKNOWN，不抛给 Web。"""
    try:
        from core.supervisor import lifecycle_state

        payload = lifecycle_state.read(lifecycle_state.path_for(state_path))
        return (
            bool(payload.get("terminal")),
            _safe_text(payload.get("outcome"), 32),
            _safe_text(payload.get("state"), 32),
        )
    except Exception:
        return False, "", "UNKNOWN"


def _load_state(state_path: Path, root: Path) -> tuple[Any | None, str]:
    """只读加载 RunState；主快照失败时试 backup，并返回固定降级原因码。"""
    from core.supervisor.state_store import StateStore
    from core.supervisor.supervisor_models import NoRunError

    backup = state_path.with_name(state_path.name + ".bak")
    try:
        store = StateStore(state_path, backup, root, state_path, backup)
    except Exception:
        return None, "UNVERIFIED"

    try:
        state = store.read_primary(migrate_legacy_fence=False)
        return state, ""
    except NoRunError:
        if not backup.is_file():
            return None, "NO_SUPERVISOR_RUN"
        try:
            return store.read_backup(), "PRIMARY_MISSING"
        except NoRunError:
            return None, "NO_SUPERVISOR_RUN"
        except Exception:
            return None, "UNVERIFIED"
    except Exception:
        try:
            return store.read_backup(), "PRIMARY_UNREADABLE"
        except NoRunError:
            return None, "NO_SUPERVISOR_RUN"
        except Exception:
            return None, "UNVERIFIED"


def _finding_status(finding: Mapping[str, Any]) -> str:
    """复用报告权威层的确认状态判定，避免两套口径。"""
    from .authority import _status_of

    return _status_of(finding)


def _module_key(unit: str, inferred: str) -> str:
    """业务单元按 ``Bxxx`` 链路聚合，避免每条业务链路各占一个模块。"""
    try:
        from core.planning import unit_kind

        if unit_kind.is_business(unit):
            body = unit_kind.strip_unit_prefix(unit)
            head, separator, _ = body.partition(":")
            if separator and head[:1].upper() == "B" and head[1:].isdigit():
                return f"业务:{head}"
            return "业务链路"
    except Exception:
        pass
    return inferred or "root"


def _unit_rows(coverage: Mapping[str, str]) -> list[dict[str, str]]:
    from core.supervisor.task_scheduler import (
        infer_unit_domain,
        infer_unit_module,
    )

    rows: list[dict[str, str]] = []
    for raw_unit, raw_status in coverage.items():
        unit = _safe_text(raw_unit, 512)
        status = _safe_text(raw_status, 32).strip().lower()
        try:
            domain = _safe_text(infer_unit_domain(unit), 64).strip() or "general"
        except Exception:
            domain = "general"
        try:
            module = _safe_text(infer_unit_module(unit), 256).strip() or "root"
        except Exception:
            module = "root"
        module = _module_key(unit, module)
        rows.append({
            "unit": unit,
            "status": status or "unknown",
            "domain": domain,
            "module": module,
        })
    return rows


def _group_rows(
    rows: Sequence[Mapping[str, str]],
    key: str,
    *,
    terminal_states: set[str] | frozenset[str],
) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get(key) or "unknown")
        group = groups.get(name)
        if group is None:
            group = {
                "key": name,
                "total": 0,
                "covered": 0,
                "pending": 0,
                "terminal": 0,
                "by_state": {},
            }
            groups[name] = group
        status = str(row.get("status") or "unknown")
        group["total"] += 1
        group["by_state"][status] = int(group["by_state"].get(status, 0)) + 1
        if status == "covered":
            group["covered"] += 1
        if status == "pending":
            group["pending"] += 1
        if status in terminal_states:
            group["terminal"] += 1
    return sorted(
        groups.values(),
        key=lambda item: (-int(item["total"]), str(item["key"])),
    )


def _run_block(
    state: Any,
    state_path: Path,
    lifecycle_terminal: bool,
    lifecycle_outcome: str,
    lifecycle_value: str,
) -> dict[str, Any]:
    status = _safe_text(getattr(getattr(state, "status", ""), "value", getattr(state, "status", "")), 64)
    terminal = status.upper() in TERMINAL_STATUSES or lifecycle_terminal
    budget = getattr(state, "budget", None)
    max_rounds = _as_int(getattr(budget, "max_rounds", 0), 0)
    summary = _read_summary(state_path)
    last_update_ts = 0.0
    if summary is not None and summary.get("ts"):
        last_update_ts = float(summary["ts"])
    # summary 是旁路文件：若主快照 mtime 更新（summary 写失败/滞后），显示 mtime，
    # 避免页面把「最后持久化时间」显示成更早的摘要时间。
    primary_mtime = _stat_pair(state_path)[0] / 1_000_000_000
    if primary_mtime > last_update_ts:
        last_update_ts = primary_mtime
    if last_update_ts <= 0:
        last_update_ts = time.time()

    history = getattr(state, "history", None)
    last_activity: dict[str, Any] | None = None
    if isinstance(history, list):
        for event in reversed(history):
            if not isinstance(event, Mapping):
                continue
            event_type = _safe_text(event.get("type"), 64)
            if not event_type or event_type in _SKIP_ACTIVITY_TYPES:
                continue
            last_activity = {
                "type": event_type,
                "at": _as_float(event.get("at"), 0.0),
                "worker_id": _safe_text(event.get("worker_id"), 128) or None,
                "round_no": _as_int(event.get("round_no"), 0) or None,
            }
            break

    return {
        "run_id": _safe_text(getattr(state, "run_id", ""), 256),
        "polling_id": _safe_text(getattr(state, "session_id", ""), 128),
        "lifecycle_id": _safe_text(getattr(state, "round_id", ""), 128),
        "life_id": _safe_text(getattr(state, "life_id", ""), 64),
        "status": status or "UNKNOWN",
        "round_no": _as_int(getattr(state, "round_no", 0), 0),
        "max_rounds": max_rounds,
        "revision": _as_int(getattr(state, "revision", 0), 0),
        "started_at": _as_float(getattr(state, "started_at", 0.0), 0.0),
        "round_started_at": _as_float(getattr(state, "round_started_at", 0.0), 0.0),
        "last_update_ts": round(last_update_ts, 3),
        "last_update_iso": _iso(last_update_ts),
        "lifecycle_terminal": bool(lifecycle_terminal),
        "lifecycle_outcome": lifecycle_outcome,
        "lifecycle_state": lifecycle_value,
        "terminal": bool(terminal),
        "active": not terminal,
        "budget_exhausted": bool(getattr(state, "budget_exhausted", False)),
        "budget_reasons": [
            _safe_text(reason, 64)
            for reason in (getattr(state, "budget_reasons", None) or [])
            if _safe_text(reason, 64)
        ][:16],
        "last_activity": last_activity,
    }


def _coverage_block(
    coverage: Mapping[str, str],
    rows: Sequence[Mapping[str, str]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from core.supervisor.observability import summarize_coverage
    from core.supervisor.supervisor_models import TERMINAL_COVERED

    summary = summarize_coverage(coverage)
    by_domain = _group_rows(rows, "domain", terminal_states=TERMINAL_COVERED)
    by_module = _group_rows(rows, "module", terminal_states=TERMINAL_COVERED)
    public = {
        "total": int(summary.get("total", 0)),
        "covered": int(summary.get("covered", 0)),
        "terminal": int(summary.get("terminal", 0)),
        "processed": int(summary.get("processed", 0)),
        "pending": int(summary.get("pending", 0)),
        "complete": bool(summary.get("complete", False)),
        "by_state": dict(summary.get("by_state", {})),
        "by_domain": by_domain,
        "by_module": by_module[:50],
        "module_total": len(by_module),
    }
    return public, list(rows)


def _workers_block(state: Any, history: Sequence[Any]) -> dict[str, Any]:
    claims = getattr(state, "claims", None)
    claims_map: Mapping[str, Any] = claims if isinstance(claims, Mapping) else {}
    by_state: dict[str, int] = {name: 0 for name in _CLAIM_STATES}
    active_leases = 0
    running_workers = 0
    now_mono = time.monotonic()
    for claim in claims_map.values():
        claim_state = _safe_text(getattr(claim, "state", "unknown"), 32) or "unknown"
        by_state[claim_state] = int(by_state.get(claim_state, 0)) + 1
        if claim_state != "active":
            continue
        expired = False
        try:
            expired = bool(claim.is_expired(now_mono=now_mono))
        except Exception:
            expired = False
        if expired:
            continue
        active_leases += 1
        if _safe_text(getattr(claim, "execution_state", ""), 32) == "running":
            running_workers += 1

    timeline: list[dict[str, Any]] = []
    for event in reversed(list(history)):
        if not isinstance(event, Mapping):
            continue
        event_type = _safe_text(event.get("type"), 64)
        if event_type not in CHECKPOINT_EVENT_TYPES:
            continue
        checkpoint_id = event.get("checkpoint_id")
        if checkpoint_id is None:
            checkpoint_id = event.get("graph_checkpoint_id")
        coverage_updates = event.get("coverage_updates")
        added_findings = event.get("added_findings")
        timeline.append({
            "at": _as_float(event.get("at"), 0.0),
            "type": event_type,
            "worker_id": _safe_text(event.get("worker_id"), 128) or None,
            "checkpoint_id": _safe_text(checkpoint_id, 128) or None,
            "round_no": _as_int(event.get("round_no"), 0) or None,
            "coverage_updates_count": len(coverage_updates)
            if isinstance(coverage_updates, (list, tuple, dict)) else 0,
            "findings_added_count": len(added_findings)
            if isinstance(added_findings, (list, tuple)) else 0,
        })
        if len(timeline) >= 100:
            break

    return {
        "claims_total": len(claims_map),
        "by_state": by_state,
        "active_leases": active_leases,
        "running_workers": running_workers,
        "timeline": timeline,
    }


def _findings_block(state: Any) -> dict[str, Any]:
    from .authority import CONFIRMED_STATUSES

    findings = getattr(state, "findings", None)
    items = findings if isinstance(findings, list) else []
    severity = Counter()
    confirmed = 0
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if _finding_status(item) in CONFIRMED_STATUSES:
            confirmed += 1
        name = _safe_text(item.get("severity"), 32).strip().lower() or "unknown"
        severity[name] += 1

    by_severity: dict[str, int] = {name: int(severity.get(name, 0)) for name in _SEVERITIES}
    for name, count in severity.items():
        if name not in by_severity:
            by_severity[name] = int(count)

    gate = _as_mapping(getattr(state, "confirmation_gate", None))
    gate_public = {
        "ready": gate.get("ready") if isinstance(gate.get("ready"), bool) else None,
        "total": _as_int(gate.get("total"), 0),
        "confirmed": _as_int(gate.get("confirmed"), 0),
        "rejected": _as_int(gate.get("rejected"), 0),
        "pending": _as_int(gate.get("pending"), 0),
    }
    return {
        "total": len(items),
        "confirmed": confirmed,
        "unconfirmed": max(0, len(items) - confirmed),
        "by_severity": by_severity,
        "gate": gate_public,
        "countersigned": False,
        "attestation_status": "",
    }


def _budget_block(state: Any, terminal: bool) -> dict[str, Any]:
    budget = getattr(state, "budget", None)
    now = time.time()
    clock = _as_float(getattr(state, "clock_high_water", 0.0), 0.0)
    started_at = _as_float(getattr(state, "started_at", 0.0), 0.0)
    round_started_at = _as_float(getattr(state, "round_started_at", 0.0), 0.0)
    completed_at = _as_float(getattr(state, "completed_at", 0.0), 0.0)

    # 预算封板后不会再有工作推进；墙钟冻结在最后一次持久化的高水位，
    # 否则页面会把「封板后闲置的天数」也算成预算消耗。reset_budget 会清
    # budget_exhausted，下一轮自然恢复按 now 计时。
    frozen = terminal or bool(getattr(state, "budget_exhausted", False))
    if frozen:
        anchor = completed_at or clock or started_at or now
    else:
        anchor = max(now, clock, started_at)

    wall_max = _as_float(getattr(budget, "max_wall_seconds", 0.0), 0.0)
    round_wall_max = _as_float(getattr(budget, "max_round_wall_seconds", 0.0), 0.0)
    tool_max = _as_int(getattr(budget, "max_tool_calls", 0), 0)
    cost_max = _as_float(getattr(budget, "max_cost_units", 0.0), 0.0)
    rounds_max = _as_int(getattr(budget, "max_rounds", 0), 0)

    wall_used = max(0.0, anchor - started_at) if started_at > 0 else 0.0
    round_wall_used = max(0.0, anchor - round_started_at) if round_started_at > 0 else 0.0
    tool_used = _as_int(getattr(state, "budget_tool_calls", 0), 0)
    cost_used = _as_float(getattr(state, "budget_cost_units", 0.0), 0.0)
    round_used = _as_int(getattr(state, "round_no", 0), 0)

    return {
        "epoch": _as_int(getattr(state, "budget_epoch", 0), 0),
        "wall": {
            "used_seconds": round(wall_used, 3),
            "max_seconds": round(wall_max, 3),
            "ratio": _ratio(wall_used, wall_max),
            "over": wall_max > 0 and wall_used >= wall_max,
        },
        "round_wall": {
            "used_seconds": round(round_wall_used, 3),
            "max_seconds": round(round_wall_max, 3),
            "ratio": _ratio(round_wall_used, round_wall_max),
            "over": round_wall_max > 0 and round_wall_used >= round_wall_max,
        },
        "tool_calls": {
            "used": tool_used,
            "max": tool_max,
            "ratio": _ratio(float(tool_used), float(tool_max)),
            "over": tool_max > 0 and tool_used >= tool_max,
            "cumulative": _as_int(getattr(state, "tool_calls", 0), 0),
        },
        "cost_units": {
            "used": round(cost_used, 4),
            "max": round(cost_max, 4),
            "ratio": _ratio(cost_used, cost_max),
            "over": cost_max > 0 and cost_used >= cost_max,
            "cumulative": round(_as_float(getattr(state, "cost_units", 0.0), 0.0), 4),
        },
        "rounds": {
            "used": round_used,
            "max": rounds_max,
            "ratio": _ratio(float(round_used), float(rounds_max)),
            "over": rounds_max > 0 and round_used >= rounds_max,
        },
    }


def _cache_key(state_path: Path, revision: int | None) -> str:
    primary = _stat_pair(state_path)
    coverage = _stat_pair(state_path.with_name(state_path.name + ".coverage.json"))
    backup = _stat_pair(state_path.with_name(state_path.name + ".coverage.bak.json"))
    fence = _read_revision_fence(state_path)
    return "|".join([
        str(state_path),
        str(revision if revision is not None else "-"),
        str(fence if fence is not None else "-"),
        *[str(part) for part in (*primary, *coverage, *backup)],
    ])


def _campaign_block(root: Path, state_path: Path) -> dict[str, Any]:
    """Read-only local multi-device campaign snapshot; never performs blocking network I/O."""
    try:
        from core.cloud_sync.campaign_client import (
            dead_letter_path_for_state,
            load_overview_cache,
            outbox_path_for_state,
            read_campaign_binding,
        )
        binding = read_campaign_binding(state_path)
    except Exception:
        return {"enabled": False, "state": "SINGLE_DEVICE"}
    if not binding:
        return {"enabled": False, "state": "SINGLE_DEVICE"}

    outbox_pending = 0
    dead_letter_count = 0
    for qpath, target in ((outbox_path_for_state(state_path), "outbox"), (dead_letter_path_for_state(state_path), "dl")):
        try:
            if qpath.is_file() and not qpath.is_symlink():
                items = (json.loads(qpath.read_text(encoding="utf-8")) or {}).get("items") or []
                if target == "outbox":
                    outbox_pending = len(items)
                else:
                    dead_letter_count = len(items)
        except Exception:
            pass

    cached = load_overview_cache(root)
    same_campaign = isinstance(cached, dict) and cached.get("campaign_id") == binding.get("campaign_id")
    global_view = cached if same_campaign else None
    return {
        "enabled": True,
        "verified": bool(global_view is not None),
        "state": str((global_view or {}).get("status") or "UNVERIFIED"),
        "campaign_id": _safe_text(binding.get("campaign_id"), 64),
        "device_id": _safe_text(binding.get("device_id"), 64),
        "lease_id": _safe_text(binding.get("lease_id"), 64),
        "allocated_count": len(binding.get("allocated_units") or []),
        "outbox_pending": outbox_pending,
        "dead_letter": dead_letter_count,
        "global": {
            "total_units": _as_int((global_view or {}).get("total_units"), 0),
            "status_counts": dict(_as_mapping((global_view or {}).get("status_counts"))),
            "finding_count": len((global_view or {}).get("finding_fingerprints") or []),
            "devices": list((global_view or {}).get("devices") or [])[:20],
            "cached_at": (global_view or {}).get("cached_at"),
        } if global_view is not None else None,
    }


def _build_core(state_path: Path, root: Path) -> tuple[dict[str, Any] | None, str]:
    state, degraded = _load_state(state_path, root)
    if state is None:
        return None, degraded or "UNVERIFIED"

    coverage = getattr(state, "coverage", None)
    if not isinstance(coverage, Mapping):
        coverage = {}
    rows = _unit_rows(coverage)
    public_coverage, all_units = _coverage_block(coverage, rows)
    lifecycle_terminal, lifecycle_outcome, lifecycle_value = _lifecycle_info(state_path)
    run = _run_block(
        state, state_path, lifecycle_terminal, lifecycle_outcome, lifecycle_value,
    )
    history = getattr(state, "history", None)
    history_items = history if isinstance(history, list) else []
    core = {
        "revision": _as_int(getattr(state, "revision", 0), 0),
        "run": run,
        "coverage": public_coverage,
        "workers": _workers_block(state, history_items),
        "findings": _findings_block(state),
        "budget": _budget_block(state, bool(run["terminal"])),
        "campaign": _campaign_block(root, state_path),
        "degraded": degraded,
        "units": all_units,
    }
    return core, ""


def _get_core(state_path: Path, root: Path) -> tuple[dict[str, Any] | None, str]:
    summary = _read_summary(state_path)
    revision = summary["revision"] if summary is not None else _read_revision_fence(state_path)
    key = _cache_key(state_path, revision)
    now = time.monotonic()
    with _CACHE_LOCK:
        if _CACHE_TTL_SECONDS > 0:
            cached = _CACHE.get(key)
            if cached is not None and now - cached[0] <= _CACHE_TTL_SECONDS:
                return cached[1], ""
        core, reason = _build_core(state_path, root)
        if core is None:
            return None, reason
        if _CACHE_TTL_SECONDS > 0:
            _CACHE[key] = (time.monotonic(), core)
            if len(_CACHE) > _CACHE_MAX_ENTRIES:
                oldest = min(_CACHE, key=lambda entry: _CACHE[entry][0])
                _CACHE.pop(oldest, None)
        return core, ""


def _unchanged(state_path: Path, since_revision: int | None) -> dict[str, Any] | None:
    if since_revision is None or since_revision < 0:
        return None
    if not state_path.is_file():
        return None
    summary = _read_summary(state_path)
    fence = _read_revision_fence(state_path)
    revision = summary["revision"] if summary is not None else fence
    if revision is None or revision != since_revision:
        return None
    # summary 是 best-effort 旁路：栅栏更高或主快照 mtime 明显晚于 summary.ts
    # 时视为滞后，回退全量读取，绝不把旧快照冒充成「未变化」。
    if summary is not None and fence is not None and fence != summary["revision"]:
        return None
    if summary is not None and float(summary.get("ts") or 0.0) > 0:
        primary_mtime = _stat_pair(state_path)[0] / 1_000_000_000
        if primary_mtime > float(summary["ts"]) + 1.0:
            return None
    return {
        "schema": LIVE_SCHEMA,
        "generated_at": round(time.time(), 3),
        "changed": False,
        "revision": revision,
        "since_revision": since_revision,
        "empty": False,
        "degraded": False,
        "reason": "",
        "status": summary["status"] if summary is not None else "",
    }


def _blockers(
    core: Mapping[str, Any],
    attestation: Mapping[str, Any] | None,
) -> list[str]:
    blockers: list[str] = []
    att = attestation or {}
    status_line = _safe_text(att.get("status_line"), 300).strip()
    countersigned = bool(att.get("countersigned"))
    if status_line and not countersigned:
        blockers.append(f"未会签: {status_line}")
    for item in att.get("gate_blockers") or []:
        text = _safe_text(item, 300).strip()
        if text:
            blockers.append(f"门禁阻断: {text}")

    findings = _as_mapping(core.get("findings"))
    gate = _as_mapping(findings.get("gate"))
    pending = _as_int(gate.get("pending"), 0)
    if gate.get("ready") is False or pending > 0:
        blockers.append(f"确认门禁未就绪: {pending} 项待确认")

    run = _as_mapping(core.get("run"))
    if run.get("budget_exhausted"):
        reasons = [
            _safe_text(reason, 64)
            for reason in (run.get("budget_reasons") or [])
            if _safe_text(reason, 64)
        ]
        blockers.append("预算封板: " + (", ".join(reasons) if reasons else "达到上限"))

    deduped: list[str] = []
    seen: set[str] = set()
    for blocker in blockers:
        if blocker not in seen:
            seen.add(blocker)
            deduped.append(blocker)
    return deduped


def _public_live(
    core: Mapping[str, Any],
    *,
    attestation: Mapping[str, Any] | None,
    timeline_limit: int,
) -> dict[str, Any]:
    findings = dict(_as_mapping(core.get("findings")))
    att = attestation or {}
    findings["countersigned"] = bool(att.get("countersigned"))
    findings["attestation_status"] = _safe_text(att.get("status_line"), 300)
    workers = dict(_as_mapping(core.get("workers")))
    timeline = workers.get("timeline")
    workers["timeline"] = list(timeline)[: max(0, timeline_limit)] if isinstance(timeline, list) else []
    return {
        "schema": LIVE_SCHEMA,
        "generated_at": round(time.time(), 3),
        "changed": True,
        "revision": _as_int(core.get("revision"), 0),
        "empty": False,
        "degraded": bool(core.get("degraded")),
        "reason": _safe_text(core.get("degraded"), 64),
        "run": dict(_as_mapping(core.get("run"))),
        "coverage": dict(_as_mapping(core.get("coverage"))),
        "workers": workers,
        "findings": findings,
        "budget": dict(_as_mapping(core.get("budget"))),
        "campaign": dict(_as_mapping(core.get("campaign"))),
        "blockers": _blockers(core, attestation),
    }


def build_live_snapshot(
    project_root: Path | str | None,
    *,
    since_revision: int | None = None,
    timeline_limit: int = 20,
    attestation: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造过程态快照；无运行态时返回显式空态而不是全 0。"""
    if project_root is None:
        return empty_snapshot("REPORT_SOURCE_NOT_PROJECT", since_revision=since_revision)
    root = Path(project_root).expanduser()
    try:
        root = root.resolve()
    except OSError:
        pass
    if not (root / ".bugx").is_dir():
        return empty_snapshot("NO_PROJECT_STATE", since_revision=since_revision)
    state_path, reason = _resolve_state_path(root)
    if state_path is None:
        return empty_snapshot(reason, since_revision=since_revision)

    unchanged = _unchanged(state_path, since_revision)
    if unchanged is not None:
        return unchanged

    core, reason = _get_core(state_path, root)
    if core is None:
        return empty_snapshot(reason, since_revision=since_revision)
    payload = _public_live(
        core, attestation=attestation, timeline_limit=timeline_limit,
    )
    payload["since_revision"] = since_revision
    return payload


def build_coverage_page(
    project_root: Path | str | None,
    *,
    since_revision: int | None = None,
    statuses: Iterable[str] = (),
    domains: Iterable[str] = (),
    modules: Iterable[str] = (),
    offset: int = 0,
    limit: int = 100,
    sort: str = "status",
) -> dict[str, Any]:
    """覆盖明细分页；筛选与排序只在已读快照上做，不新增数据源。"""
    if project_root is None:
        return _empty_coverage_page("REPORT_SOURCE_NOT_PROJECT", since_revision=since_revision)
    root = Path(project_root).expanduser()
    try:
        root = root.resolve()
    except OSError:
        pass
    if not (root / ".bugx").is_dir():
        return _empty_coverage_page("NO_PROJECT_STATE", since_revision=since_revision)
    state_path, reason = _resolve_state_path(root)
    if state_path is None:
        return _empty_coverage_page(reason, since_revision=since_revision)

    unchanged = _unchanged(state_path, since_revision)
    if unchanged is not None:
        return unchanged

    core, reason = _get_core(state_path, root)
    if core is None:
        return _empty_coverage_page(reason, since_revision=since_revision)

    status_filter = {str(value).strip().lower() for value in statuses if str(value).strip()}
    domain_filter = {str(value).strip() for value in domains if str(value).strip()}
    module_filter = {str(value).strip() for value in modules if str(value).strip()}
    rows = _as_list(core.get("units"))
    filtered = [
        row for row in rows
        if (not status_filter or str(row.get("status")) in status_filter)
        and (not domain_filter or str(row.get("domain")) in domain_filter)
        and (not module_filter or str(row.get("module")) in module_filter)
    ]
    if sort == "unit":
        filtered.sort(key=lambda row: (str(row.get("unit")), str(row.get("status"))))
    elif sort == "module":
        filtered.sort(key=lambda row: (str(row.get("module")), str(row.get("unit"))))
    elif sort == "domain":
        filtered.sort(key=lambda row: (str(row.get("domain")), str(row.get("unit"))))
    else:
        filtered.sort(key=lambda row: (
            _STATUS_SORT_ORDER.get(str(row.get("status")), 99),
            str(row.get("module")),
            str(row.get("unit")),
        ))

    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(limit), 500))
    page = filtered[safe_offset: safe_offset + safe_limit]
    return {
        "schema": LIVE_SCHEMA,
        "generated_at": round(time.time(), 3),
        "changed": True,
        "revision": _as_int(core.get("revision"), 0),
        "since_revision": since_revision,
        "empty": False,
        "degraded": bool(core.get("degraded")),
        "reason": _safe_text(core.get("degraded"), 64),
        "total": len(filtered),
        "offset": safe_offset,
        "limit": safe_limit,
        "has_more": safe_offset + safe_limit < len(filtered),
        "units": page,
        "coverage": dict(_as_mapping(core.get("coverage"))),
        "blockers": [],
    }


__all__ = [
    "LIVE_SCHEMA",
    "build_coverage_page",
    "build_live_snapshot",
    "empty_snapshot",
]
