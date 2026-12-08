#!/usr/bin/env python3
"""session_watchdog.py — 无人值守会话看门狗（Session Watchdog）。

为什么需要它：runtime 心跳过去只由宿主 MCP 通道与编排阶段维护。宿主用 CLI
连跑 judge 波次时，MCP 通道可能长时间不在场，runtime 在 600s 心跳超时后被
孤儿裁决为 aborted，而审计实际仍在推进；随后 post 被 ``runtime_active`` 门
拒绝，宿主只能被迫 --final 封存或重开回合。2026-12-05 tokcaddy W28 实测：
09:04 起跑，09:16 被判 aborted，而 judge 波次持续到 10:45+。

本看门狗只做三件事，且全部有界、可审计：

1. **进展门控心跳**：只有观测到真实进展证据（Supervisor revision 变化、
   judge 产物更新、宿主通道心跳新鲜、仍有有效租约的 claim）时才续 runtime
   心跳。无证据时绝不心跳——不能把死宿主伪装成活着。
2. **孤儿救援**：runtime 被 ``orphaned_session_reconciled`` 误杀、但
   Supervisor 仍 RUNNING 且仍有进展证据时，调用
   ``session_runtime.recover_orphaned_runtime`` 恢复（每次会话最多 3 次）。
   人为 abort/预算耗尽/终态一律不救援。
3. **收敛退出**：runtime 终态、长时间无进展或超过硬墙钟时退出，不常驻空转。

单实例由 ``.bugx/locks/session-watchdog.lock`` 的跨进程文件锁保证；由
``pre --autonomous`` 自动拉起。禁用：``BUGX_DISABLE_WATCHDOG=1``。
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
import datetime as dt
import json
import os
import time
from pathlib import Path
from typing import Any

INTERVAL_SECONDS = 5.0
HEARTBEAT_WRITE_SECONDS = 60.0
ACTIVITY_WINDOW_SECONDS = 180.0
HOST_HEARTBEAT_FRESH_SECONDS = 90.0
RECOVERY_EVIDENCE_WINDOW_SECONDS = 900.0
ABANDON_EXIT_SECONDS = 1800.0
POST_GRACE_SECONDS = 1800.0
MAX_WALL_SECONDS = 4 * 3600.0
MAX_RECOVERIES = 3

_TERMINAL_EVENTS = {"orphaned_session_reconciled", "aborted", "completed"}


def _log(message: str) -> None:
    stamp = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[watchdog {stamp}] {message}", flush=True)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _parse_epoch(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    return None


class _SupervisorView:
    """Supervisor 状态缓存：只在 mtime/size 变化时重新解析大 JSON。"""

    def __init__(self) -> None:
        self._stamp: tuple[int, int] | None = None
        self.revision = -1
        self.status = ""
        self.completed_at: float | None = None
        self.claims: dict[str, Any] = {}

    def refresh(self, path: Path) -> None:
        try:
            stat = path.stat()
        except OSError:
            return
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp == self._stamp:
            return
        payload = _read_json(path)
        if not isinstance(payload, dict):
            return
        self._stamp = stamp
        try:
            self.revision = int(payload.get("revision") or -1)
        except (TypeError, ValueError):
            self.revision = -1
        self.status = str(payload.get("status") or "")
        self.completed_at = _parse_epoch(payload.get("completed_at"))
        claims = payload.get("claims")
        self.claims = claims if isinstance(claims, dict) else {}

    def live_claims(self, now: float) -> int:
        count = 0
        for claim in self.claims.values():
            if not isinstance(claim, dict):
                continue
            if str(claim.get("state") or "") not in {"active", "submitted"}:
                continue
            expires = _parse_epoch(claim.get("lease_expires_at"))
            if expires is not None and expires > now:
                count += 1
        return count


def _judge_activity(scope: Any) -> float:
    """judge 目录最近一次产物写入时间（collect/settle/roundup）。"""
    judge_dir = scope.state_root / "judge"
    latest = 0.0
    try:
        entries = list(judge_dir.iterdir())
    except OSError:
        return 0.0
    for entry in entries:
        try:
            latest = max(latest, entry.stat().st_mtime)
        except OSError:
            continue
        if not entry.is_dir():
            continue
        try:
            children = list(entry.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                latest = max(latest, child.stat().st_mtime)
            except OSError:
                continue
    return latest


def _host_activity(scope: Any) -> float:
    """宿主注册表最近一次心跳（MCP host channel 每 5s 刷新）。"""
    payload = _read_json(scope.state_root / "hosts.json")
    if not isinstance(payload, dict):
        return 0.0
    hosts = payload.get("hosts")
    if not isinstance(hosts, dict):
        return 0.0
    latest = 0.0
    for entry in hosts.values():
        if not isinstance(entry, dict):
            continue
        beat = _parse_epoch(entry.get("last_heartbeat_at"))
        if beat is not None:
            latest = max(latest, beat)
    return latest


def _last_abort_is_orphan(runtime: dict[str, Any]) -> bool:
    for event in reversed(runtime.get("events") or []):
        if not isinstance(event, dict):
            continue
        if event.get("event") in _TERMINAL_EVENTS:
            return event.get("event") == "orphaned_session_reconciled"
    return False


def _abandoned(
    monotonic_now: float, started: float, last_evidence_at: float | None,
) -> bool:
    """没有证据不等于立即放弃：晚启动的看门狗要给宿主一个观察窗口。"""
    if last_evidence_at is None:
        return monotonic_now - started > ABANDON_EXIT_SECONDS
    return monotonic_now - last_evidence_at > ABANDON_EXIT_SECONDS


def _load_runtime(scope: Any) -> dict[str, Any]:
    from core.launch_phases import session_runtime

    with session_runtime._pinned_runtime_paths(scope.runtime, scope.runtime_lock):
        state = session_runtime.load_runtime(reconcile=False)
    return dict(state)


def _heartbeat(scope: Any) -> bool:
    from core.launch_phases import session_runtime

    try:
        with session_runtime._pinned_runtime_paths(scope.runtime, scope.runtime_lock):
            _state, updated = session_runtime.heartbeat_runtime()
    except (OSError, ValueError, RuntimeError):
        return False
    return bool(updated)


def _recover(scope: Any) -> bool:
    from core.launch_phases import session_runtime

    try:
        with session_runtime._pinned_runtime_paths(scope.runtime, scope.runtime_lock):
            _state, recovered = session_runtime.recover_orphaned_runtime(
                actor="session-watchdog",
                max_recoveries=MAX_RECOVERIES,
            )
    except (OSError, ValueError, RuntimeError):
        return False
    return bool(recovered)


def _watchdog_lock_path(scope: Any) -> Path:
    """每个 lifecycle 一个锁：新 Round 的看门狗不会被旧 Round 的观察窗挡住。"""
    name = getattr(getattr(scope, "lifecycle_root", None), "name", "") or "lifecycle"
    return scope.locks_root / f"session-watchdog-{name}.lock"


def _current_lifecycle_changed(scope: Any) -> bool:
    """current.json 已切到新 lifecycle 时，旧看门狗必须退出，避免守错 runtime。"""
    from core import bugx_paths

    try:
        current = bugx_paths.require(scope.root)
    except (OSError, RuntimeError, ValueError):
        return False
    return Path(current.runtime) != Path(scope.runtime)


def _loop(scope: Any) -> int:
    supervisor = _SupervisorView()
    started = time.monotonic()
    last_heartbeat_write = 0.0
    last_revision: int | None = None
    last_evidence_at: float | None = None
    recoveries = 0

    _log(f"watching {scope.root} (runtime={scope.runtime})")
    while True:
        if _current_lifecycle_changed(scope):
            _log("current lifecycle changed; stop watching the old runtime")
            return 0
        now = time.time()
        monotonic_now = time.monotonic()
        supervisor.refresh(scope.supervisor)
        runtime = _load_runtime(scope)
        state = str(runtime.get("state") or "")
        active = bool(runtime.get("active"))

        judge_mtime = _judge_activity(scope)
        host_beat = _host_activity(scope)
        live_claims = supervisor.live_claims(now)
        revision_changed = (
            last_revision is not None and supervisor.revision != last_revision
        )
        last_revision = supervisor.revision

        evidence = (
            revision_changed
            or (judge_mtime and now - judge_mtime <= ACTIVITY_WINDOW_SECONDS)
            or (host_beat and now - host_beat <= HOST_HEARTBEAT_FRESH_SECONDS)
            or live_claims > 0
        )
        if evidence:
            last_evidence_at = monotonic_now

        if state == "completed":
            _log("runtime completed; exit")
            return 0

        if state == "running" and active:
            supervisor_terminal = (
                supervisor.status in {"COMPLETE", "INCOMPLETE", "FAILED"}
                and supervisor.completed_at is not None
            )
            settle_grace = (
                supervisor_terminal
                and now - float(supervisor.completed_at or now) <= POST_GRACE_SECONDS
            )
            if evidence or settle_grace:
                if monotonic_now - last_heartbeat_write >= HEARTBEAT_WRITE_SECONDS:
                    updated = _heartbeat(scope)
                    last_heartbeat_write = monotonic_now
                    if updated:
                        _log(
                            "heartbeat renewed"
                            f" (revision={supervisor.revision},"
                            f" live_claims={live_claims},"
                            f" judge_age={round(max(0.0, now - judge_mtime), 1) if judge_mtime else 'n/a'})"
                        )
            elif _abandoned(monotonic_now, started, last_evidence_at):
                _log("no progress evidence within abandon window; stop watching")
                return 0
        elif state == "aborted" and not active:
            recent_evidence = (
                last_evidence_at is not None
                and monotonic_now - last_evidence_at <= RECOVERY_EVIDENCE_WINDOW_SECONDS
            )
            # checkpoint 提交后若暂无其他在途 claim，Supervisor 会处于 CHECKPOINT
            # 等待下一波 claim / judge / post；该非终态同样允许救援被误杀的 runtime。
            if (
                recent_evidence
                and supervisor.status in {"RUNNING", "CHECKPOINT"}
                and _last_abort_is_orphan(runtime)
                and recoveries < MAX_RECOVERIES
            ):
                if _recover(scope):
                    recoveries += 1
                    last_heartbeat_write = 0.0
                    _log(
                        f"orphaned runtime recovered (recovery {recoveries}/{MAX_RECOVERIES})"
                    )
                    continue
            if _abandoned(monotonic_now, started, last_evidence_at):
                _log("runtime aborted without recent progress; stop watching")
                return 0
        else:
            # idle/paused/unknown：没有可守护的活动会话。
            if _abandoned(monotonic_now, started, last_evidence_at):
                _log(f"runtime state={state or 'missing'}; stop watching")
                return 0

        if monotonic_now - started > MAX_WALL_SECONDS:
            _log("max wall time reached; stop watching")
            return 0
        time.sleep(INTERVAL_SECONDS)


def run(root: Path) -> int:
    from core import bugx_paths
    from core.secure_atomic import LockUnavailable, file_lock

    try:
        scope = bugx_paths.require(root)
    except (OSError, RuntimeError, ValueError) as exc:
        _log(f"project layout unavailable: {exc}")
        return 0
    lock_path = _watchdog_lock_path(scope)
    try:
        with file_lock(lock_path, mode="try"):
            return _loop(scope)
    except LockUnavailable:
        _log("another watchdog is already running; exit")
        return 0


def status(root: Path) -> int:
    from core import bugx_paths
    from core.secure_atomic import LockUnavailable, file_lock

    try:
        scope = bugx_paths.require(root)
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"running": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    try:
        with file_lock(_watchdog_lock_path(scope), mode="try"):
            running = False  # 能拿到锁 = 当前没有看门狗持有
    except LockUnavailable:
        running = True
    print(
        json.dumps(
            {
                "running": running,
                "root": str(scope.root),
                "runtime": str(scope.runtime),
                "supervisor": str(scope.supervisor),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BugX unattended session watchdog")
    sub = parser.add_subparsers(dest="action", required=True)
    run_cmd = sub.add_parser("run", help="start the watchdog loop (single instance)")
    run_cmd.add_argument("--root", type=Path, required=True)
    status_cmd = sub.add_parser("status", help="print watchdog liveness")
    status_cmd.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    root = Path(os.path.expanduser(str(args.root))).resolve()
    if args.action == "status":
        return status(root)
    return run(root)


if __name__ == "__main__":
    raise SystemExit(main())
