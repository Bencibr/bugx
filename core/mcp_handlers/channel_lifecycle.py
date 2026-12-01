#!/usr/bin/env python3
"""core/mcp_handlers/channel_lifecycle.py - MCP 通道生命周期、空闲退出与心跳维持。"""

from __future__ import annotations
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅注解
    from core.skills.bugx_mcp_server import BugxMcpService

import json
import math
import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path

import core.bugx_paths as bugx_paths

HOST_SESSION_HEARTBEAT_INTERVAL_SECONDS = 5.0

def _pid_alive(pid: object) -> bool:
    """跨平台 PID 存活检测：存活 True，死亡/无权限确认死亡 False。

    Unix 用 kill(pid, 0)；Windows 用 OpenProcess 轮询（无 psutil 依赖）。
    ESRCH=死亡；EPERM=进程存在但无权限（视为存活，避免误杀）。
    """
    from core.skills import mcp_session_proof

    if not mcp_session_proof.is_valid_pid(pid):
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True  # 查不到退出码，保守视为存活
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True  # 检测本身失败，保守视为存活，不自愈
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True  # 存在但无权限，视为存活
        except OSError:
            return True  # 其他 OS 错误，保守视为存活


_HOST_CHANNEL_STATE_TTL_SECONDS = 3600.0

# ---------------------------------------------------------------------------
# DOC-230 3.1/3.2：MCP 通道生命周期自清（原则 P-E：进程生命周期必须有自终止条件，
# **不依赖宿主正确回收**）。多宿主注册已替代独占 controller lease；这里只保留
# 空闲/孤儿自退、心跳和旧冲突快照的读取自愈。
# ---------------------------------------------------------------------------
_CHANNEL_IDLE_ENV = {
    "host": "BUGX_HOST_IDLE_SELF_EXIT",
    "worker": "BUGX_MCP_IDLE_EXIT_SECONDS",
}
_DEFAULT_CHANNEL_IDLE_SELF_EXIT_SECONDS = 1800.0
_CHANNEL_IDLE_CHECK_INTERVAL_SECONDS = 30.0
# 第四批修复（收尾空转治理）：owner（宿主）进程死亡的独立快速检查。
# 实证（3 份 receipt）：会话 post/idle 后空转 30-64min 才自释放；宿主进程
# 死亡后 controller 空转最长 48min——墙钟乘数 3-6.7× 的主源。空闲自退阈值
# （1800s，设计值不放宽）只保护"宿主还活着但暂时不说话"的场景；宿主进程
# 本身死亡是确定性信号，必须与 idle 周期解耦、快速收敛：
#   * 检查节奏：每 _CHANNEL_OWNER_WATCH_INTERVAL_SECONDS 看一次孤儿化；
#   * 触发条件：getppid 相对启动时父 PID 变化（孤儿化，PID 复用方向安全——
#     复用会让 getppid 保持稳定不触发）+ 通道空闲 ≥ 60s + 无进行中调用。
# 由此"宿主死亡 → controller 自释放"的延迟从 30-64min 收敛到 ≤75s。
_CHANNEL_OWNER_WATCH_INTERVAL_SECONDS = 15.0
_CHANNEL_ORPHAN_MIN_IDLE_SECONDS = 60.0


def _idle_self_exit_seconds(role: str) -> float:
    """通道空闲自退阈值（秒）。``<=0`` 显式禁用；非法/非有限值回退默认。"""
    raw = (os.environ.get(_CHANNEL_IDLE_ENV.get(role, "")) or "").strip()
    if not raw:
        return _DEFAULT_CHANNEL_IDLE_SELF_EXIT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_CHANNEL_IDLE_SELF_EXIT_SECONDS
    if value != value or value in (float("inf"), float("-inf")):
        return _DEFAULT_CHANNEL_IDLE_SELF_EXIT_SECONDS
    return value


class _ChannelActivity:
    """本进程的通道活动记录：空闲自退的**唯一判据**（原则 P-C 闲置语义）。

    用**活动**而非进程存活判定"被遗弃"：任何一次工具调用都刷新
    ``last_activity_at``；``inflight`` 计数保证"正在执行的工具调用"不会被误退。
    """

    def __init__(self, role: str) -> None:
        self.role = role
        self.started_at = time.time()
        self.last_activity_at = self.started_at
        self._last_monotonic = time.monotonic()
        self._inflight = 0
        self._lock = threading.Lock()
        self.worker_ids: set[str] = set()

    def touch(self, *, worker_id: object = None) -> None:
        with self._lock:
            self.last_activity_at = time.time()
            self._last_monotonic = time.monotonic()
            if isinstance(worker_id, str) and worker_id:
                self.worker_ids.add(worker_id)

    def enter(self) -> None:
        with self._lock:
            self._inflight += 1
            self.last_activity_at = time.time()
            self._last_monotonic = time.monotonic()

    def leave(self) -> None:
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def idle_seconds(self) -> float:
        with self._lock:
            return max(0.0, time.monotonic() - self._last_monotonic)



def _channel_active_claim_keys(service: "BugxMcpService") -> list[str] | None:
    """读取项目内活跃 claim 的键；**读不到返回 None**（不确定即不自退，fail-safe）。"""
    try:
        state = service.get_supervisor().status()
        claims = getattr(state, "active_claims", None)
        if not isinstance(claims, Mapping):
            return None
        return [str(key) for key in claims]
    except Exception:  # noqa: BLE001 - 只读探测，任何失败都按"不确定"处理
        return None


def _channel_idle_exit_reason(
    service: "BugxMcpService", activity: "_ChannelActivity",
) -> str | None:
    """返回自退理由；``None`` 表示不满足自退前置条件。

    前置条件（DOC-230 3.1 层 2 / 3.2，含审计 R2-Q3/R2-Q6 裁定）：
    1. 阈值启用且空闲超阈值；
    2. **无进行中的工具调用**；
    3. 无会被本次退出影响的活跃 claim——
       * worker 通道：本通道用过的 worker_id 名下不得有活跃 claim
         （含"已 claim 未 start"的 R2-Q6 窗口）；
       * host 通道：**项目内任何活跃 claim 都不得存在**，否则可能让等待宿主
         决策的 worker 被永久挂起（R2-Q3）。
    读不到状态时**不自退**（fail-safe：宁可多活一轮，不可误退）。
    """
    threshold = _idle_self_exit_seconds(activity.role)
    if threshold <= 0:
        return None
    idle = activity.idle_seconds()
    if idle < threshold:
        return None
    if activity.inflight:
        return None
    claims = _channel_active_claim_keys(service)
    if claims is None:
        return None
    if activity.role == "worker":
        relevant = [
            key for key in claims
            if any(worker_id and worker_id in key for worker_id in activity.worker_ids)
        ]
        if relevant:
            return None
    elif claims:
        return None
    return f"idle {idle:.0f}s >= {threshold:.0f}s"


def _record_lifecycle_event(service: "BugxMcpService", event_type: str, **fields: object) -> None:
    """把通道生命周期事件写入项目审计链；best-effort（失败不阻断自退）。"""
    try:
        supervisor = service.get_supervisor()
        supervisor._mutate(
            lambda state, now: supervisor._append_event(state, event_type, now, **fields)
        )
    except Exception:  # noqa: BLE001 - 审计写入失败不得阻断生命周期动作
        return


def _channel_self_retire(
    service: "BugxMcpService",
    activity: "_ChannelActivity",
    reason: str,
    *,
    exit_hook: "Callable[[int], None] | None" = None,
) -> None:
    """写审计事件 → 退出（空闲/孤儿自退的实际让位动作）。"""
    _record_lifecycle_event(
        service, "mcp_channel_self_retired",
        role=activity.role, pid=os.getpid(),
        idle_seconds=round(activity.idle_seconds(), 3), reason=reason,
    )
    try:
        service.clear_session_proof()
    except (OSError, ValueError, RuntimeError):
        pass
    hook = exit_hook or os._exit
    hook(0)


def _orphaned_owner_reason(
    activity: "_ChannelActivity", initial_parent_pid: int,
) -> str | None:
    """owner（宿主）进程死亡的快速自释放判据；不满足返回 ``None``（fail-safe）。

    三个前置条件同时满足才自释放（宁可多活一轮，不可误退）：
    1. 仅 host（controller）角色——worker 通道沿用空闲自退；
    2. 无进行中的工具调用；
    3. 父进程 PID 相对启动时发生变化（孤儿化）且通道已空闲
       ≥ ``_CHANNEL_ORPHAN_MIN_IDLE_SECONDS``。
    读不到 ppid 时按"不确定"处理，不自退。
    """
    if activity.role != "host":
        return None
    if activity.inflight:
        return None
    try:
        current_ppid = os.getppid()
    except OSError:
        return None
    if current_ppid == initial_parent_pid:
        return None
    if activity.idle_seconds() < _CHANNEL_ORPHAN_MIN_IDLE_SECONDS:
        return None
    return (
        f"owner process dead (initial parent pid {initial_parent_pid},"
        f" current ppid {current_ppid}); orphaned controller self-release"
    )


def _channel_idle_monitor_loop(
    service: "BugxMcpService",
    activity: "_ChannelActivity",
    stop: threading.Event,
    *,
    interval: float | None = None,
    exit_hook: "Callable[[int], None] | None" = None,
    initial_parent_pid: int | None = None,
) -> None:
    """后台检查线程：空闲自退与孤儿 owner 快速自释放**解耦**为双周期。

    * 空闲自退：每 ``interval``（默认 _CHANNEL_IDLE_CHECK_INTERVAL_SECONDS）
      秒按原前置条件判定一次；
    * 孤儿自释放（第四批修复）：每 _CHANNEL_OWNER_WATCH_INTERVAL_SECONDS
      秒独立判定一次（:func:`_orphaned_owner_reason`），宿主死亡后不再空转
      满 1800s idle 超时。
    """
    period = _CHANNEL_IDLE_CHECK_INTERVAL_SECONDS if interval is None else interval
    try:
        period = max(0.05, float(period))
    except (TypeError, ValueError):
        period = _CHANNEL_IDLE_CHECK_INTERVAL_SECONDS
    idle_elapsed = 0.0
    # 第四批修复（收尾空转治理）可达性：孤儿检测与 idle 自退各用独立计时器。
    # 曾共用一个 idle_elapsed——它在 period（默认 30s）处被清零，永远够不到
    # 孤儿门槛 60s，导致 _orphaned_owner_reason 不可达、宿主死亡后仍空转满
    # 1800s idle（红证据：驱动 40 跳检测调用 0 次）。双计时器让 docstring
    # 承诺的"解耦为双周期"成为事实。
    owner_watch_elapsed = 0.0
    while not stop.is_set():
        wait_slice = max(
            0.05, min(_CHANNEL_OWNER_WATCH_INTERVAL_SECONDS, period),
        )
        if stop.wait(wait_slice):
            return
        idle_elapsed += wait_slice
        owner_watch_elapsed += wait_slice
        if (
            initial_parent_pid is not None
            and owner_watch_elapsed >= _CHANNEL_ORPHAN_MIN_IDLE_SECONDS
        ):
            reason = _orphaned_owner_reason(activity, initial_parent_pid)
            if reason is not None:
                _channel_self_retire(
                    service, activity, reason, exit_hook=exit_hook,
                )
                return
        if idle_elapsed >= period:
            idle_elapsed = 0.0
            reason = _channel_idle_exit_reason(service, activity)
            if reason is not None:
                _channel_self_retire(
                    service, activity, reason, exit_hook=exit_hook,
                )
                return


def _host_channel_state_path(state_root: Path) -> Path:
    """DOC-230 3.3：host 通道可用性状态文件（引擎目录外，运行态）。"""
    return state_root / "host-channel-unavailable.json"


def _clear_host_channel_unavailable(state_root: Path) -> None:
    """host 通道成功启动时清除冲突记录（只删普通文件，不穿透符号链接）。"""
    path = _host_channel_state_path(state_root)
    try:
        if path.is_symlink() or not path.is_file():
            return
        path.unlink()
    except OSError:
        return


def _read_host_channel_unavailable(
    state_root: Path,
) -> tuple[dict[str, object] | None, bool]:
    """Return a live conflict snapshot and whether a stale record was cleared."""
    path = _host_channel_state_path(state_root)
    try:
        if path.is_symlink() or not path.is_file():
            return None, path.exists() or path.is_symlink()
        if path.stat().st_size > 64 * 1024:
            _clear_host_channel_unavailable(state_root)
            return None, True
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, False
    except (OSError, UnicodeError, ValueError, OverflowError, RecursionError):
        _clear_host_channel_unavailable(state_root)
        return None, True
    if not isinstance(payload, Mapping):
        _clear_host_channel_unavailable(state_root)
        return None, True

    def finite_number(value: object, *, positive: bool) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(number) or (number <= 0 if positive else number < 0):
            return None
        return number

    observed_at = finite_number(payload.get("observed_at"), positive=True)
    ttl = finite_number(payload.get("ttl_seconds"), positive=False)
    if observed_at is None or ttl is None:
        _clear_host_channel_unavailable(state_root)
        return None, True
    age = time.time() - observed_at
    if age < -300.0 or age > ttl:
        _clear_host_channel_unavailable(state_root)
        return None, True

    holder_pid = payload.get("holder_pid")
    if holder_pid is not None:
        from core.skills import mcp_session_proof

        holder_token = payload.get("holder_process_start_token")
        if (
            not mcp_session_proof.is_valid_pid(holder_pid)
            or not isinstance(holder_token, str)
            or not holder_token.strip()
            or not _pid_alive(holder_pid)
            or not mcp_session_proof.start_tokens_match(
                holder_token, mcp_session_proof.process_start_token(holder_pid),
            )
        ):
            _clear_host_channel_unavailable(state_root)
            return None, True
    return dict(payload), False


def _host_session_heartbeat_once(root: Path) -> bool:
    """Refresh the host Session runtime without bypassing its state machine."""
    try:
        from core.launch_phases import session_runtime

        scope = bugx_paths.require(root)
        # 不能直接赋 session_runtime.RUNTIME_FILE：runtime_lock() 与
        # load_runtime() 都会按 _project_root() 重算并覆盖它，root 参数随之
        # 静默失效（MCP 服务不 chdir，cwd 未必是绑定项目）。必须钉住路径。
        with session_runtime._pinned_runtime_paths(scope.runtime, scope.runtime_lock):
            _, updated = session_runtime.heartbeat_runtime(owner_pid=os.getpid())
        return updated
    except (ImportError, OSError, TimeoutError, ValueError, RuntimeError):
        # MCP must remain available when a project has no active Session or
        # its runtime is already in a terminal/corrupt state; post will report
        # the authoritative failure through its normal gate.
        return False


def _host_session_heartbeat_loop(service: "BugxMcpService", stop: threading.Event) -> None:
    """Keep the host Session and multi-host registry alive while its MCP stdio channel is open."""
    while not stop.is_set():
        _host_session_heartbeat_once(service.root)
        heartbeat_host = getattr(service, "heartbeat_host", None)
        if callable(heartbeat_host):
            heartbeat_host()
        service.refresh_session_proof()
        if stop.wait(HOST_SESSION_HEARTBEAT_INTERVAL_SECONDS):
            return


# (Argument validation helpers imported from mcp_handlers)


# (compact_json, format_result, serialize_value imported from mcp_handlers)


# (next_action imported from mcp_handlers)


