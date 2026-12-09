#!/usr/bin/env python3
"""受控的进程 Worker 执行器。

所有需要 BugX 代为启动的进程都经过这里：标准流落盘避免孙进程继承
PIPE 导致父进程退出后 ``communicate`` 永久等待；每个进程组独立启动，
超时、输出超限或父进程结束时都会回收整组进程。

POSIX 运行期间还会观察后代进程，回收已经观察到的 ``setsid`` 逃逸组。
这只能提供 best-effort containment：无特权 macOS 没有通用 cgroup，父进程
被 SIGKILL、或后代在观察间隙瞬时 fork/setsid 时，Python ``finally`` 无法
保证清理。此类边界通过 ``unobserved_escape_possible`` 明确暴露；已观察但
无法确认清理的后代则标记 ``recovery_required``，绝不伪装成干净成功。
"""

from __future__ import annotations

import hashlib
import os
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from core.infra.process_tree import (
    popen_group_kwargs,
    terminate_process_tree as _shared_terminate_process_tree,
)


DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024
OUTPUT_LIMIT_EXIT_CODE = 125
RECOVERY_REQUIRED_EXIT_CODE = 126
_POLL_INTERVAL_SECONDS = 0.05
_DESCENDANT_POLL_SECONDS = 0.1
_KILL_GRACE_SECONDS = 0.5
_KILL_VERIFY_SECONDS = 1.0
_MAX_OBSERVED_PROCESSES = 8192
_MAX_RESIDUAL_PROCESSES = 128
_MAX_CLEANUP_ERRORS = 32
_DARWIN_ZOMBIE_STATUS = 5

# 全仓唯一的 shell 语法判据。任何「字符串命令 → argv」的转换都必须复用
# ``split_argv``，禁止各模块再各自维护一份运算符清单（否则新增运算符时
# 会出现漏改一处就静默放行 shell 注入的漂移）。
SHELL_PUNCTUATION = ";&|<>`$()"
SHELL_OPERATORS = frozenset({
    ";", "&", "&&", "|", "||", "<", ">", ">>", "<<", "<&", ">&",
    "`", "$(", "(", ")",
})


class WorkerExecutionError(RuntimeError):
    """Worker 进程参数或执行边界无效。"""


def split_argv(
    template: str,
    *,
    error_factory: Callable[[str], Exception] = WorkerExecutionError,
) -> list[str]:
    """把命令模板解析为 argv 数组，并拒绝未授权的 shell 语法。

    这是仓库中「字符串命令 → argv」的单一实现。调用方传入的字符串命令一律
    先经过本函数，绝不交给 ``shell=True``：shell 解释会带来命令拼接、重定向
    与管道注入，而 BugX 的命令入参来自 Worker（其上下文必然携带被审计项目的
    不可信源码）。

    ``error_factory`` 让各领域模块保留自己的异常类型（值错误语义一致）。
    """
    if not isinstance(template, str):
        raise error_factory("命令模板必须是字符串")
    lexer = shlex.shlex(template, posix=True, punctuation_chars=SHELL_PUNCTUATION)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        argv = list(lexer)
    except ValueError as exc:
        raise error_factory(f"命令无法解析: {exc}") from exc
    if not argv:
        raise error_factory("命令不能为空")
    if any(token in SHELL_OPERATORS for token in argv):
        raise error_factory("命令包含 shell 运算符；如确需使用，请显式传入 --allow-shell")
    return argv


def _validate_command(command: Sequence[str]) -> list[str]:
    if isinstance(command, (str, bytes)):
        raise WorkerExecutionError("command 必须是 argv 数组，禁止 shell 字符串")
    argv = list(command)
    if not argv or any(not isinstance(item, str) or not item for item in argv):
        raise WorkerExecutionError("command 必须是非空字符串数组")
    if os.name == "nt" and argv:
        resolved_exe = shutil.which(argv[0])
        if resolved_exe:
            argv[0] = resolved_exe
    return argv


@dataclass(frozen=True)
class _ProcessRecord:
    pid: int
    ppid: int
    pgid: int
    start_token: str
    state: str


def _record_is_live(record: _ProcessRecord) -> bool:
    if sys.platform.startswith("linux"):
        return record.state != "Z"
    if sys.platform == "darwin":
        return record.state != str(_DARWIN_ZOMBIE_STATUS)
    return True


def _linux_process_record(pid: int) -> _ProcessRecord | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        # comm may contain spaces and parentheses. Fields after its final ')'
        # start at state (field 3); ppid=field 4, pgrp=field 5, starttime=field 22.
        fields = raw[raw.rindex(")") + 2:].split()
        return _ProcessRecord(
            pid=pid,
            ppid=int(fields[1]),
            pgid=int(fields[2]),
            start_token=f"linux:{int(fields[19])}",
            state=fields[0],
        )
    except (OSError, ValueError, IndexError):
        return None


_DARWIN_LIBPROC: object | None = None
_DARWIN_PROC_INFO_TYPE: object | None = None


def _darwin_process_snapshot() -> tuple[dict[int, _ProcessRecord], list[str]]:
    """Enumerate processes through libproc, without executing ``ps``."""
    import ctypes

    global _DARWIN_LIBPROC, _DARWIN_PROC_INFO_TYPE
    try:
        if _DARWIN_LIBPROC is None:
            class ProcBsdInfo(ctypes.Structure):
                _fields_ = [
                    ("pbi_flags", ctypes.c_uint32),
                    ("pbi_status", ctypes.c_uint32),
                    ("pbi_xstatus", ctypes.c_uint32),
                    ("pbi_pid", ctypes.c_uint32),
                    ("pbi_ppid", ctypes.c_uint32),
                    ("pbi_uid", ctypes.c_uint32),
                    ("pbi_gid", ctypes.c_uint32),
                    ("pbi_ruid", ctypes.c_uint32),
                    ("pbi_rgid", ctypes.c_uint32),
                    ("pbi_svuid", ctypes.c_uint32),
                    ("pbi_svgid", ctypes.c_uint32),
                    ("rfu_1", ctypes.c_uint32),
                    ("pbi_comm", ctypes.c_char * 16),
                    ("pbi_name", ctypes.c_char * 32),
                    ("pbi_nfiles", ctypes.c_uint32),
                    ("pbi_pgid", ctypes.c_uint32),
                    ("pbi_pjobc", ctypes.c_uint32),
                    ("e_tdev", ctypes.c_uint32),
                    ("e_tpgid", ctypes.c_uint32),
                    ("pbi_nice", ctypes.c_int32),
                    ("pbi_start_tvsec", ctypes.c_uint64),
                    ("pbi_start_tvusec", ctypes.c_uint64),
                ]

            library = ctypes.CDLL("/usr/lib/libproc.dylib")
            library.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
            library.proc_listallpids.restype = ctypes.c_int
            library.proc_pidinfo.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                ctypes.c_void_p, ctypes.c_int,
            ]
            library.proc_pidinfo.restype = ctypes.c_int
            _DARWIN_LIBPROC = library
            _DARWIN_PROC_INFO_TYPE = ProcBsdInfo

        library = _DARWIN_LIBPROC
        info_type = _DARWIN_PROC_INFO_TYPE
        if library is None or info_type is None:  # pragma: no cover - defensive
            return {}, ["darwin libproc state unavailable"]
        buffer = ctypes.create_string_buffer(_MAX_OBSERVED_PROCESSES * ctypes.sizeof(ctypes.c_int))
        written = library.proc_listallpids(buffer, len(buffer))
        if written < 0:
            return {}, ["darwin process table could not be enumerated"]
        if written >= _MAX_OBSERVED_PROCESSES:
            return {}, ["darwin process table exceeded the observation bound"]
        records: dict[int, _ProcessRecord] = {}
        # proc_listallpids returns the number of PIDs, not a byte count.
        for index in range(written):
            offset = index * ctypes.sizeof(ctypes.c_int)
            pid = int.from_bytes(buffer.raw[offset:offset + 4], "little")
            if pid <= 0:
                continue
            info = info_type()
            size = library.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
            if size != ctypes.sizeof(info) or info.pbi_pid != pid:
                continue
            seconds = int(info.pbi_start_tvsec)
            micros = int(info.pbi_start_tvusec)
            records[pid] = _ProcessRecord(
                pid=pid,
                ppid=int(info.pbi_ppid),
                pgid=int(info.pbi_pgid),
                start_token=f"darwin:{seconds}.{micros}" if seconds > 0 else "",
                state=str(info.pbi_status),
            )
        return records, []
    except (OSError, AttributeError, TypeError, ValueError, ctypes.ArgumentError) as exc:
        return {}, [f"darwin process observation failed: {type(exc).__name__}: {exc}"]


def _process_snapshot() -> tuple[dict[int, _ProcessRecord], list[str]]:
    if sys.platform.startswith("linux"):
        try:
            entries = sorted(int(name) for name in os.listdir("/proc") if name.isdigit())
        except OSError as exc:
            return {}, [f"linux process table could not be enumerated: {exc}"]
        errors: list[str] = []
        if len(entries) > _MAX_OBSERVED_PROCESSES:
            errors.append("linux process table exceeded the observation bound")
            entries = entries[:_MAX_OBSERVED_PROCESSES]
        records: dict[int, _ProcessRecord] = {}
        for pid in entries:
            record = _linux_process_record(pid)
            if record is not None:
                records[pid] = record
        return records, errors
    if sys.platform == "darwin":
        return _darwin_process_snapshot()
    return {}, ["descendant observation is unavailable on this POSIX platform"]


def _read_process_record(pid: int) -> _ProcessRecord | None:
    if sys.platform.startswith("linux"):
        return _linux_process_record(pid)
    if sys.platform == "darwin":
        records, _ = _darwin_process_snapshot()
        return records.get(pid)
    return None


class _ProcessTracker:
    """Track only processes observed as descendants of this invocation."""

    def __init__(self, root_pid: int) -> None:
        self.root_pid = root_pid
        self.root_pgid = root_pid
        self.observed: dict[int, _ProcessRecord] = {}
        self.current: dict[int, _ProcessRecord] = {}
        self.escaped_groups: set[int] = set()
        self.unidentified_escaped_groups: set[int] = set()
        self.errors: list[str] = []
        self.last_observe = 0.0

    def _error(self, message: str) -> None:
        if message not in self.errors and len(self.errors) < _MAX_CLEANUP_ERRORS:
            self.errors.append(message)

    def observe(self, *, force: bool = False, discover: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self.last_observe < _DESCENDANT_POLL_SECONDS:
            return
        self.last_observe = now
        records, errors = _process_snapshot()
        for error in errors:
            self._error(error)
        self.current = records
        if not discover:
            # The root has been reaped and its numeric PID may be recycled. Only
            # refresh identities that were already bound before the reap.
            for pid, previous in tuple(self.observed.items()):
                current = records.get(pid)
                if current is not None and current.start_token == previous.start_token:
                    self.observed[pid] = current
            return

        descendants = {self.root_pid}
        for pid, previous in self.observed.items():
            current = records.get(pid)
            if current is not None and current.start_token == previous.start_token:
                descendants.add(pid)

        changed = True
        while changed:
            changed = False
            for record in records.values():
                if record.ppid not in descendants or record.pid in descendants:
                    continue
                descendants.add(record.pid)
                changed = True

        root = records.get(self.root_pid)
        if root is not None and root.pgid != self.root_pgid:
            self._error(f"root process {self.root_pid} left its expected process group")
        for pid in descendants:
            record = records.get(pid)
            if record is None:
                continue
            self.observed[pid] = record
            if pid == self.root_pid or record.pgid == self.root_pgid:
                continue
            if record.start_token:
                self.escaped_groups.add(record.pgid)
            else:
                self.unidentified_escaped_groups.add(record.pgid)
                self._error(
                    f"escaped descendant group {record.pgid} has no verifiable process identity"
                )


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        # An inaccessible group is not evidence that cleanup succeeded.
        return True


def _send_group_signal(
    process: subprocess.Popen[bytes],
    tracker: _ProcessTracker,
    pgid: int,
    sig: int,
) -> str | None:
    """Signal a group only through an observed, still-bound incarnation."""
    for previous in sorted(tracker.observed.values(), key=lambda item: item.pid):
        if previous.pgid != pgid or not previous.start_token:
            continue
        current = _read_process_record(previous.pid)
        if (
            current is not None
            and current.pgid == pgid
            and current.start_token == previous.start_token
        ):
            break
    else:
        if not _group_exists(pgid):
            return None
        if pgid == process.pid and process.returncode is None:
            # run_bounded deliberately leaves the root unreaped until all group
            # signals are sent, so this PGID cannot have been recycled.
            pass
        else:
            return f"process group {pgid} remains but no observed identity could be verified"
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return None
    except OSError as exc:
        return f"could not signal process group {pgid} with {sig}: {exc}"
    return None


def _residual_processes(tracker: _ProcessTracker) -> list[dict[str, object]]:
    residual: list[dict[str, object]] = []
    for pid, previous in sorted(tracker.observed.items()):
        current = tracker.current.get(pid)
        if (
            current is None
            or current.start_token != previous.start_token
            or not _record_is_live(current)
        ):
            continue
        residual.append({
            "pid": pid,
            "pgid": current.pgid,
            "process_start_token": current.start_token,
            "reason": "observed descendant remains alive after process-group cleanup",
        })
        if len(residual) >= _MAX_RESIDUAL_PROCESSES:
            tracker._error("residual process list exceeded the reporting bound")
            break
    return residual


def _cleanup_payload(
    *,
    status: str,
    recovery_required: bool,
    residual_processes: list[dict[str, object]],
    residual_groups: set[int],
    observed_descendants: set[int],
    escaped_groups: set[int],
    errors: list[str],
) -> dict[str, object]:
    return {
        "status": status,
        "recovery_required": recovery_required,
        "residual_processes": residual_processes,
        "residual_process_groups": sorted(residual_groups),
        "observed_descendant_pids": sorted(observed_descendants),
        "observed_escaped_process_groups": sorted(escaped_groups),
        "errors": errors[:_MAX_CLEANUP_ERRORS],
        "unobserved_escape_possible": True,
        "controller_crash_cleanup": "not_guaranteed",
    }


def terminate_group(
    process: subprocess.Popen[bytes],
    *,
    tracker: _ProcessTracker | None = None,
) -> dict[str, object]:
    """Terminate the isolated group and any already-observed escaped groups.

    The legacy two-argument shape remains for callers that own a raw ``Popen``.
    ``run_bounded`` always supplies a tracker and leaves the root unreaped until
    group signaling is complete, avoiding PID/PGID reuse during cleanup.
    """
    errors: list[str] = []
    if os.name != "posix" or tracker is None:
        if os.name != "posix":
            nt_res = _shared_terminate_process_tree(process.pid, proc=process, grace_seconds=0.5)
            nt_err = nt_res.get("error")
            if nt_err and not nt_res.get("killed"):
                errors.append(str(nt_err))
            return _cleanup_payload(
                status="recovery_required" if errors else str(nt_res.get("method") or "taskkill_tree"),
                recovery_required=bool(errors),
                residual_processes=[], residual_groups=set(),
                observed_descendants=set(), escaped_groups=set(), errors=errors,
            )
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
            pass
        deadline = time.monotonic() + _KILL_GRACE_SECONDS
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"process leader {process.pid} could not be reaped: {exc}")
        return _cleanup_payload(
            status="recovery_required" if errors else "group_cleanup_only",
            recovery_required=bool(errors), residual_processes=[],
            residual_groups=set(), observed_descendants=set(),
            escaped_groups=set(), errors=errors,
        )

    tracker.observe(force=True, discover=process.returncode is None)
    groups = {tracker.root_pgid, *tracker.escaped_groups}
    deferred_signal_errors: list[tuple[int, str]] = []
    for pgid in sorted(groups):
        error = _send_group_signal(process, tracker, pgid, signal.SIGTERM)
        if error:
            deferred_signal_errors.append((pgid, error))

    deadline = time.monotonic() + _KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        tracker.observe(force=True, discover=process.returncode is None)
        remaining = {pgid for pgid in groups if _group_exists(pgid)}
        live_descendants = False
        for pid, previous in tracker.observed.items():
            current = tracker.current.get(pid)
            if (
                pid != tracker.root_pid
                and current is not None
                and current.start_token == previous.start_token
                and _record_is_live(current)
            ):
                live_descendants = True
                break
        if (
            _process_exit_observed(process)
            and not live_descendants
            and not (remaining - {tracker.root_pgid})
        ):
            # The TERM pass already ran. With no observed live descendant,
            # proceed directly to the force-kill pass instead of waiting out
            # the grace period merely because the unreaped leader is a zombie.
            break
        if not remaining:
            break
        time.sleep(0.02)

    # A descendant may have called setsid during the TERM grace period. Include
    # every group observed before the force-kill pass, not only the first set.
    groups.update(tracker.escaped_groups)
    remaining = {pgid for pgid in groups if _group_exists(pgid)}
    for pgid in sorted(remaining):
        error = _send_group_signal(process, tracker, pgid, signal.SIGKILL)
        if error:
            deferred_signal_errors.append((pgid, error))

    try:
        process.wait(timeout=_KILL_VERIFY_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=_KILL_VERIFY_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"process leader {process.pid} could not be reaped: {exc}")

    # Never signal the root PGID after wait(): its PID may now be reused. Refresh
    # known descendants only, then verify the observed residual set.
    deadline = time.monotonic() + _KILL_VERIFY_SECONDS
    while True:
        tracker.observe(force=True, discover=False)
        residual = _residual_processes(tracker)
        residual_groups = {pgid for pgid in groups if _group_exists(pgid)}
        residual_groups.update(
            pgid for pgid in tracker.unidentified_escaped_groups if _group_exists(pgid)
        )
        if (not residual and not residual_groups) or time.monotonic() >= deadline:
            break
        time.sleep(0.02)

    # macOS may return EPERM for killpg while an exited leader is the group's
    # only member (a zombie). Defer signal errors until after reaping: a gone
    # group is clean; a still-present group remains an explicit recovery need.
    for pgid, error in deferred_signal_errors:
        if pgid in residual_groups or any(
            isinstance(item, dict) and item.get("pgid") == pgid
            for item in residual
        ):
            errors.append(error)

    errors.extend(tracker.errors)
    recovery_required = bool(errors or residual or residual_groups)
    return _cleanup_payload(
        status="recovery_required" if recovery_required else "observed_clean",
        recovery_required=recovery_required,
        residual_processes=residual,
        residual_groups=residual_groups,
        observed_descendants=set(tracker.observed) - {tracker.root_pid},
        escaped_groups=tracker.escaped_groups | tracker.unidentified_escaped_groups,
        errors=errors,
    )


def _process_exit_observed(process: subprocess.Popen[bytes]) -> bool:
    """Observe exit without reaping the root and releasing its PGID."""
    if os.name == "posix" and hasattr(os, "waitid"):
        try:
            return os.waitid(
                os.P_PID, process.pid,
                os.WEXITED | os.WNOHANG | os.WNOWAIT,
            ) is not None
        except (AttributeError, ChildProcessError, OSError):
            pass
    if os.name == "posix":
        record = _read_process_record(process.pid)
        if record is not None:
            return not _record_is_live(record)
    return process.poll() is not None


def _decode_pair(stdout_path: Path, stderr_path: Path, limit: int) -> tuple[str, str]:
    remaining = limit
    decoded: list[str] = []
    for path in (stdout_path, stderr_path):
        if remaining <= 0:
            decoded.append("")
            continue
        try:
            with path.open("rb") as handle:
                raw = handle.read(remaining)
        except OSError:
            raw = b""
        decoded.append(raw.decode("utf-8", errors="replace"))
        remaining -= len(raw)
    return decoded[0], decoded[1]


def _prefer_selector_capture() -> bool:
    return os.name == "posix"


def run_bounded(
    command: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    stdin_path: Path | None = None,
    timeout: float | None = None,
    capture: bool = True,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    liveness: Callable[[], bool] | None = None,
    stop_when: Callable[[], bool] | None = None,
    max_total_timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """启动一个有界 Worker 进程并回收其整个进程组。

    返回对象保留 ``subprocess.CompletedProcess`` 兼容形状，并增加：
    ``timed_out``、``output_exceeded``、``pid``、``duration_seconds``、
    ``cleanup``、``cleanup_status``、``recovery_required`` 等执行与清理元数据。

    ``liveness`` 提供「仍有进展」信号时，``timeout`` 语义从硬上限变为
    无进展上限：每次 liveness 为真都会滑动续期 ``timeout`` 窗口；
    ``max_total_timeout`` 是含续期在内的绝对硬上限，防止无限续期。
    ``stop_when`` 是调用方提供的外部终止门；命中后立即回收进程组，
    并在结果上标记 ``stop_requested``。
    """
    argv = _validate_command(command)
    if not cwd.is_dir():
        raise WorkerExecutionError(f"cwd 不是目录: {cwd}")
    if timeout is not None and (not isinstance(timeout, (int, float)) or timeout <= 0):
        raise WorkerExecutionError("timeout 必须是正数")
    if liveness is not None and not callable(liveness):
        raise WorkerExecutionError("liveness 必须是可调用对象")
    if stop_when is not None and not callable(stop_when):
        raise WorkerExecutionError("stop_when 必须是可调用对象")
    if max_total_timeout is not None and (
        not isinstance(max_total_timeout, (int, float)) or max_total_timeout <= 0
    ):
        raise WorkerExecutionError("max_total_timeout 必须是正数")
    if not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
        raise WorkerExecutionError("max_output_bytes 必须是正整数")
    stdin_handle = None
    if stdin_path is not None:
        if not isinstance(stdin_path, Path):
            stdin_path = Path(stdin_path)
        if stdin_path.is_symlink() or not stdin_path.is_file():
            raise WorkerExecutionError(f"stdin_path 不是普通文件: {stdin_path}")
        try:
            stdin_handle = stdin_path.open("rb")
        except OSError as exc:
            raise WorkerExecutionError(f"stdin_path 无法打开: {stdin_path}") from exc

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="bugx-worker-") as temporary:
        stdout_path = Path(temporary) / "stdout.log"
        stderr_path = Path(temporary) / "stderr.log"
        pipe_capture = capture and _prefer_selector_capture()
        thread_pipe_capture = capture and not pipe_capture
        stdout_handle = None
        stderr_handle = None
        stdout_sink = None
        stderr_sink = None
        stdout_read_fd: int | None = None
        stderr_read_fd: int | None = None
        stdout_write_fd: int | None = None
        stderr_write_fd: int | None = None
        read_fds: set[int] = set()
        selector: selectors.BaseSelector | None = None
        reader_threads: list[threading.Thread] = []
        output_lock = threading.Lock()
        process: subprocess.Popen[bytes] | None = None
        tracker: _ProcessTracker | None = None
        cleanup: dict[str, object] = {}
        timed_out = False
        stop_requested = False
        output_exceeded = False
        output_size = 0

        def close_fd(fd: int | None) -> None:
            if fd is None:
                return
            try:
                os.close(fd)
            except OSError:
                pass

        try:
            if pipe_capture:
                stdout_read_fd, stdout_write_fd = os.pipe()
                try:
                    stderr_read_fd, stderr_write_fd = os.pipe()
                except BaseException:
                    close_fd(stdout_read_fd)
                    close_fd(stdout_write_fd)
                    raise
                stdout_sink = stdout_path.open("wb", buffering=0)
                stderr_sink = stderr_path.open("wb", buffering=0)
                selector = selectors.DefaultSelector()
                read_fds.update((stdout_read_fd, stderr_read_fd))
                for fd in (stdout_read_fd, stderr_read_fd):
                    os.set_blocking(fd, False)
                    selector.register(fd, selectors.EVENT_READ)
                child_stdout: object = stdout_write_fd
                child_stderr: object = stderr_write_fd
            elif thread_pipe_capture:
                # Windows: capture pipes via bounded reader threads so max_output_bytes
                # protects against OOM just as POSIX selector capture does.
                stdout_sink = stdout_path.open("wb", buffering=0)
                stderr_sink = stderr_path.open("wb", buffering=0)
                child_stdout = subprocess.PIPE
                child_stderr = subprocess.PIPE
            else:
                stdout_handle = stdout_path.open("wb") if capture else subprocess.DEVNULL
                stderr_handle = stderr_path.open("wb") if capture else subprocess.DEVNULL
                child_stdout = stdout_handle
                child_stderr = stderr_handle

            sinks = {
                stdout_read_fd: stdout_sink,
                stderr_read_fd: stderr_sink,
            }

            def drain_capture(*, final: bool) -> None:
                nonlocal output_size, output_exceeded
                if selector is None:
                    return
                while True:
                    try:
                        events = selector.select(0 if final else _POLL_INTERVAL_SECONDS)
                    except (OSError, ValueError):
                        output_exceeded = True
                        return
                    if not events:
                        return
                    for key, _ in events:
                        fd = int(key.fd)
                        try:
                            raw = os.read(fd, 65536)
                        except BlockingIOError:
                            continue
                        except OSError:
                            output_exceeded = True
                            return
                        if not raw:
                            try:
                                selector.unregister(fd)
                            except (KeyError, ValueError):
                                pass
                            close_fd(fd)
                            read_fds.discard(fd)
                            continue
                        remaining = max_output_bytes - output_size
                        prefix = raw[:remaining]
                        sink = sinks.get(fd)
                        written = 0
                        if prefix and sink is not None:
                            try:
                                written = sink.write(prefix)
                            except OSError:
                                output_exceeded = True
                                return
                            output_size += written
                        if written != len(prefix) or len(raw) > remaining:
                            output_exceeded = True
                            return
                    if not final:
                        return

            spawn_kwargs = popen_group_kwargs()
            process = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=None if env is None else dict(env),
                stdin=stdin_handle if stdin_handle is not None else subprocess.DEVNULL,
                stdout=child_stdout,
                stderr=child_stderr,
                **spawn_kwargs,
            )
            if thread_pipe_capture:
                def _drain_stream_bounded(stream: Any, sink: Any) -> None:
                    nonlocal output_size, output_exceeded
                    if stream is None or sink is None:
                        return
                    try:
                        while True:
                            chunk = stream.read(65536)
                            if not chunk:
                                break
                            with output_lock:
                                remaining = max_output_bytes - output_size
                                if remaining <= 0:
                                    output_exceeded = True
                                    break
                                prefix = chunk[:remaining]
                                written = sink.write(prefix) if prefix else 0
                                output_size += written
                                if written != len(prefix) or len(chunk) > remaining:
                                    output_exceeded = True
                                    break
                    except OSError:
                        pass

                for stream_obj, sink_obj in (
                    (process.stdout, stdout_sink),
                    (process.stderr, stderr_sink),
                ):
                    t = threading.Thread(
                        target=_drain_stream_bounded,
                        args=(stream_obj, sink_obj),
                        daemon=True,
                    )
                    t.start()
                    reader_threads.append(t)
            # The controller must not retain pipe writers: otherwise EOF would
            # depend on the controller rather than the child process tree.
            close_fd(stdout_write_fd)
            stdout_write_fd = None
            close_fd(stderr_write_fd)
            stderr_write_fd = None
            if os.name == "posix":
                tracker = _ProcessTracker(process.pid)
            hard_deadline = (
                None if max_total_timeout is None else started + float(max_total_timeout)
            )
            deadline = None if timeout is None else started + float(timeout)
            while not _process_exit_observed(process):
                now = time.monotonic()
                if stop_when is not None and stop_when():
                    stop_requested = True
                    timed_out = True
                    break
                if hard_deadline is not None and now >= hard_deadline:
                    timed_out = True
                    break
                if deadline is not None and now >= deadline:
                    if liveness is not None and liveness():
                        deadline = now + float(timeout)
                    else:
                        timed_out = True
                        break
                if tracker is not None:
                    tracker.observe()
                if pipe_capture:
                    drain_capture(final=False)
                    if output_exceeded:
                        break
                elif thread_pipe_capture:
                    with output_lock:
                        exceeded_now = output_exceeded
                    if exceeded_now:
                        break
                    time.sleep(_POLL_INTERVAL_SECONDS)
                else:
                    time.sleep(_POLL_INTERVAL_SECONDS)
            if pipe_capture and not output_exceeded:
                drain_capture(final=True)
            if tracker is not None:
                tracker.observe(force=True, discover=process.returncode is None)
        finally:
            # One cleanup path covers normal completion, timeout, exceptions,
            # and KeyboardInterrupt. The isolated process group prevents a
            # cancelled host from outliving its controller.
            try:
                if process is not None:
                    try:
                        cleanup = terminate_group(process, tracker=tracker)
                    except Exception as exc:
                        cleanup_errors = [
                            f"tracked process cleanup failed: {type(exc).__name__}: {exc}"
                        ]
                        try:
                            fallback = terminate_group(process)
                            cleanup_errors.extend(fallback.get("errors") or [])
                        except Exception as fallback_exc:
                            cleanup_errors.append(
                                "fallback process cleanup failed: "
                                f"{type(fallback_exc).__name__}: {fallback_exc}"
                            )
                        residual_groups = {process.pid} if _group_exists(process.pid) else set()
                        cleanup = _cleanup_payload(
                            status="recovery_required",
                            recovery_required=True,
                            residual_processes=[],
                            residual_groups=residual_groups,
                            observed_descendants=(
                                set(tracker.observed) - {tracker.root_pid}
                                if tracker is not None else set()
                            ),
                            escaped_groups=(
                                tracker.escaped_groups | tracker.unidentified_escaped_groups
                                if tracker is not None else set()
                            ),
                            errors=cleanup_errors,
                        )
                active_exception = sys.exc_info()[1]
                if active_exception is not None and cleanup:
                    # Exception paths must not lose residual/recovery evidence
                    # merely because no CompletedProcess can be returned.
                    try:
                        active_exception.cleanup = cleanup
                        active_exception.cleanup_status = cleanup.get("status", "not_observed")
                        active_exception.recovery_required = bool(cleanup.get("recovery_required"))
                        active_exception.residual_processes = cleanup.get("residual_processes", [])
                    except Exception:
                        pass
            finally:
                if stdin_handle is not None:
                    try:
                        stdin_handle.close()
                    except OSError:
                        pass
                for thr in reader_threads:
                    thr.join(timeout=1.0)
                if process is not None:
                    for pipe_stream in (process.stdout, process.stderr):
                        if pipe_stream is not None:
                            try:
                                pipe_stream.close()
                            except OSError:
                                pass
                for handle in (stdout_handle, stderr_handle, stdout_sink, stderr_sink):
                    if handle is not None and hasattr(handle, "close"):
                        try:
                            handle.close()
                        except OSError:
                            pass
                for fd in tuple(read_fds):
                    close_fd(fd)
                close_fd(stdout_write_fd)
                close_fd(stderr_write_fd)
                if selector is not None:
                    selector.close()

        returncode = 1 if process is None or process.returncode is None else process.returncode
        if output_exceeded:
            # 输出被截断时不能把“看似成功但证据不完整”上报为成功；也不能
            # 把本控制器主动终止产生的 SIGTERM 伪装成命令自身退出码。
            returncode = OUTPUT_LIMIT_EXIT_CODE
        if cleanup.get("recovery_required") and returncode == 0:
            returncode = RECOVERY_REQUIRED_EXIT_CODE
        stdout, stderr = _decode_pair(stdout_path, stderr_path, max_output_bytes) if capture else (None, None)
        result = subprocess.CompletedProcess(argv, returncode, stdout, stderr)
        result.timed_out = timed_out  # type: ignore[attr-defined]
        result.stop_requested = stop_requested  # type: ignore[attr-defined]
        result.output_exceeded = output_exceeded  # type: ignore[attr-defined]
        result.pid = process.pid if process is not None else None  # type: ignore[attr-defined]
        result.duration_seconds = max(0.0, time.monotonic() - started)  # type: ignore[attr-defined]
        result.stdout_sha256 = (  # type: ignore[attr-defined]
            hashlib.sha256((stdout or "").encode("utf-8")).hexdigest()
        )
        result.stderr_sha256 = (  # type: ignore[attr-defined]
            hashlib.sha256((stderr or "").encode("utf-8")).hexdigest()
        )
        result.cleanup = cleanup  # type: ignore[attr-defined]
        result.cleanup_status = cleanup.get("status", "not_started")  # type: ignore[attr-defined]
        result.recovery_required = bool(cleanup.get("recovery_required"))  # type: ignore[attr-defined]
        result.residual_processes = cleanup.get("residual_processes", [])  # type: ignore[attr-defined]
        return result


__all__ = [
    "DEFAULT_MAX_OUTPUT_BYTES", "OUTPUT_LIMIT_EXIT_CODE",
    "RECOVERY_REQUIRED_EXIT_CODE", "SHELL_OPERATORS", "SHELL_PUNCTUATION",
    "WorkerExecutionError", "run_bounded", "split_argv", "terminate_group",
]
