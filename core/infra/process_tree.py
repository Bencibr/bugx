#!/usr/bin/env python3
"""Cross-platform process-tree termination and parent/command-line inspection."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any


def popen_group_kwargs(*, detached: bool = False) -> dict[str, Any]:
    """Return cross-platform ``subprocess.Popen`` isolation kwargs."""
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        if detached:
            flags |= getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


def terminate_process_tree(
    pid: int | None,
    *,
    proc: subprocess.Popen[Any] | None = None,
    pgid: int | None = None,
    owns_group: bool = True,
    grace_seconds: float = 1.5,
) -> dict[str, Any]:
    """Terminate a process and its descendants cleanly across POSIX and Windows.

    Never invokes ``os.getpgid`` / ``os.killpg`` / ``signal.SIGKILL`` on Windows.
    Uses ``taskkill /PID <pid> /T /F`` on Windows and bounded ``SIGTERM -> SIGKILL``
    group cleanup on POSIX.
    """
    target_pid = pid if (pid is not None and pid > 0) else getattr(proc, "pid", None)
    if target_pid is None or target_pid <= 0:
        return {
            "status": "no_pid",
            "method": "none",
            "pid": target_pid,
            "pgid": pgid,
            "killed": False,
            "error": None,
        }

    if proc is not None and proc.poll() is not None:
        return {
            "status": "already_exited",
            "method": "none",
            "pid": target_pid,
            "pgid": pgid,
            "killed": True,
            "error": None,
        }

    if os.name == "nt":
        taskkill_error: str | None = None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            res = subprocess.run(
                ["taskkill", "/PID", str(target_pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
                creationflags=creationflags,
            )
            if res.returncode == 0:
                return {
                    "status": "terminated",
                    "method": "taskkill_tree",
                    "pid": target_pid,
                    "pgid": None,
                    "killed": True,
                    "error": None,
                }
            taskkill_error = (res.stderr or res.stdout or "").strip() or f"taskkill exit {res.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            taskkill_error = str(exc)

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
                return {
                    "status": "terminated_fallback_parent",
                    "method": "proc_kill",
                    "pid": target_pid,
                    "pgid": None,
                    "killed": True,
                    "error": taskkill_error,
                }
            except OSError as exc:
                taskkill_error = f"{taskkill_error}; proc.kill={exc}" if taskkill_error else str(exc)
        try:
            os.kill(target_pid, signal.SIGTERM)
            return {
                "status": "terminated_fallback_signal",
                "method": "os_kill_sigterm",
                "pid": target_pid,
                "pgid": None,
                "killed": True,
                "error": taskkill_error,
            }
        except OSError as exc:
            return {
                "status": "kill_failed",
                "method": "taskkill_and_fallback",
                "pid": target_pid,
                "pgid": None,
                "killed": False,
                "error": f"{taskkill_error}; os.kill={exc}" if taskkill_error else str(exc),
            }

    # POSIX path
    target_pgid = pgid
    if target_pgid is None and owns_group:
        try:
            target_pgid = os.getpgid(target_pid)
        except OSError:
            target_pgid = None

    def _send(sig: int) -> str | None:
        if owns_group and target_pgid and hasattr(os, "killpg"):
            try:
                os.killpg(target_pgid, sig)
                return None
            except ProcessLookupError:
                return None
            except OSError as exc:
                if proc is not None:
                    try:
                        proc.send_signal(sig)
                        return None
                    except ProcessLookupError:
                        return None
                    except OSError as exc2:
                        return str(exc2)
                return str(exc)
        try:
            os.kill(target_pid, sig)
            return None
        except ProcessLookupError:
            return None
        except OSError as exc:
            return str(exc)

    err = _send(signal.SIGTERM)
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return {
                "status": "terminated",
                "method": "posix_group_sigterm" if owns_group and target_pgid else "posix_sigterm",
                "pid": target_pid,
                "pgid": target_pgid,
                "killed": True,
                "error": err,
            }
        time.sleep(0.02)

    if proc is None or proc.poll() is None:
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        err_kill = _send(sigkill)
        if err_kill and not err:
            err = err_kill
    return {
        "status": "terminated" if err is None else "kill_failed",
        "method": "posix_group_sigkill" if owns_group and target_pgid else "posix_sigkill",
        "pid": target_pid,
        "pgid": target_pgid,
        "killed": err is None,
        "error": err,
    }


def parent_pid(pid: int) -> int | None:
    """Return parent PID for *pid* across POSIX and Windows without blocking."""
    if pid <= 0:
        return None
    if os.name == "posix":
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""
        if raw:
            tail = raw.rsplit(")", 1)[-1].split()
            if len(tail) >= 2:
                try:
                    return int(tail[1])
                except ValueError:
                    return None
        try:
            res = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode == 0 and res.stdout.strip():
            try:
                return int(res.stdout.split()[0])
            except (ValueError, IndexError):
                return None
        return None

    if os.name == "nt":  # pragma: no cover - Win32 Toolhelp32 snapshot
        try:
            import ctypes
            from ctypes import wintypes

            class _ProcessEntry32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260),
                ]

            th32cs_snapprocess = 0x00000002
            invalid_handle = ctypes.c_void_p(-1).value
            kernel32 = ctypes.windll.kernel32
            snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
            if not snap or snap == invalid_handle:
                return None
            try:
                entry = _ProcessEntry32W()
                entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
                if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                    return None
                while True:
                    if int(entry.th32ProcessID) == int(pid):
                        return int(entry.th32ParentProcessID)
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
            finally:
                kernel32.CloseHandle(snap)
        except (OSError, AttributeError, ValueError):
            return None
    return None


def pid_command_line(pid: int) -> str | None:
    """Return command line for *pid* on POSIX or Windows; None when unverifiable."""
    if pid <= 0:
        return None
    if os.name == "posix":
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            raw = b""
        if raw:
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        try:
            res = subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return None

    if os.name == "nt":  # pragma: no cover - Windows CIM fallback
        ps_cmd = (
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}'; "
            "if ($p -and $p.CommandLine) { Write-Output $p.CommandLine }"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for shell_exe in ("powershell", "pwsh"):
            try:
                res = subprocess.run(
                    [shell_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=3,
                    creationflags=creationflags,
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                continue
    return None


__all__ = [
    "parent_pid",
    "pid_command_line",
    "popen_group_kwargs",
    "terminate_process_tree",
]
