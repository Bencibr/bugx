#!/usr/bin/env python3
"""BugX Issue & Session Diagnostics Uploader.

Extracts session history from .bugx/sessions/, captures execution logs and
environment fingerprint, applies 3-level sensitive data redaction, and uploads
the diagnostic bundle via Gzip to BugX Server.
"""

from __future__ import annotations

import atexit
import gzip
import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from core.cloud_sync.consent import error_redaction_level
from core.cloud_sync.device_identity import get_device_id
from core.cloud_sync.endpoint_router import configured_base_url, select_lowest_latency_endpoint
from core.cloud_sync.sensitive_filter import redact_diagnostics_payload, redact_sensitive_text
from core.infra.client_metadata import client_headers, client_version, tls_context
import core.secure_atomic as secure_atomic

logger = logging.getLogger(__name__)

ERROR_PATTERNS = re.compile(
    r"(?i)\b(?:error|exception|fail(?:ed|ure)?|traceback|panic|segfault|crash)\b"
)


def find_latest_error_session(project_root: Path) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """智能定位最近一次包含错误标记的会话；若无错误会话则回退到最近一次会话。

    D16：自动发现全程无符号链接——只接受项目目录树内、父链无 symlink 的普通
    ``*.json`` 文件（与显式 ``session_id`` 路径共用同一 ``_safe_project_*`` 边界）。
    符号链接（叶子或父目录）、FIFO、目录、越界文件一律不进入候选，也不产生任何
    read；单个损坏/非法会话只跳过该候选，不影响其它候选。

    返回: (session_id, session_data_dict, extracted_error_snippet)
    """
    root = Path(project_root)
    sessions_dir = _safe_project_directory(root, root / ".bugx" / "sessions")
    if sessions_dir is None:
        return None, None, None

    candidate_files: list[tuple[float, Path]] = []
    try:
        entries = list(sessions_dir.iterdir())
    except OSError:
        return None, None, None
    for entry in entries:
        if not entry.name.endswith(".json") or entry.name in {"index.json", "s1.json"}:
            continue
        safe_path = _safe_project_file(root, entry)
        if safe_path is None:
            continue
        try:
            stat_result = safe_path.stat()
        except OSError:
            continue
        candidate_files.append((stat_result.st_mtime, safe_path))

    if not candidate_files:
        return None, None, None

    # 先收集并验证全部安全路径，再按 mtime 从新到旧排序（同刻按名稳定排序）。
    candidate_files.sort(key=lambda item: (item[0], item[1].name), reverse=True)

    fallback_session_id: str | None = None
    fallback_data: dict[str, Any] | None = None

    for _, path in candidate_files:
        # 最终读取前按同一边界复核（TOCTOU：候选收集后目录可能被替换）。
        safe_path = _safe_project_file(root, path)
        if safe_path is None:
            continue
        try:
            content = safe_path.read_text(encoding="utf-8", errors="replace")
            data = json.loads(content)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        sid = data.get("session_id") or data.get("id") or path.stem
        if not fallback_session_id:
            fallback_session_id = sid
            fallback_data = data

        # 检查 messages 中是否存在错误信息
        messages = data.get("messages") or []
        if not isinstance(messages, list):
            continue
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            text = str(msg.get("content") or "")
            parts = msg.get("parts") or []
            if not isinstance(parts, list):
                continue
            for part in parts:
                if isinstance(part, dict) and "text" in part:
                    text += "\n" + str(part["text"])

            if ERROR_PATTERNS.search(text):
                # 提取首行或核心错误片段作为摘要
                error_snippet = ""
                for line in text.splitlines():
                    sline = line.strip()
                    if sline and ERROR_PATTERNS.search(sline):
                        error_snippet = sline[:200]
                        break
                if not error_snippet and text.strip():
                    error_snippet = text.strip().splitlines()[0][:200]
                return sid, data, error_snippet

    return fallback_session_id, fallback_data, None


def collect_environment_context() -> dict[str, Any]:
    """收集 OS、Python、Node、Git 与宿主环境上下文元数据。"""
    env: dict[str, Any] = {
        "os": platform.system(),
        "os_release": platform.release(),
        "os_arch": platform.machine(),
        "python_version": platform.python_version(),
        "bugx_version": client_version(),
        "device_id": get_device_id(),
        "host": os.environ.get("BUGX_HOST", "cli"),
        "node_version": None,
        "git_commit": None,
    }

    # 尝试获取 Node 版本
    try:
        proc = subprocess.run(
            ["node", "-v"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            env["node_version"] = proc.stdout.strip()
    except Exception:
        pass

    # 尝试获取 Git Commit
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            env["git_commit"] = proc.stdout.strip()
    except Exception:
        pass

    return env


def _safe_project_path(
    project_root: Path,
    candidate: Path,
    *,
    directory: bool = False,
) -> Path | None:
    """Resolve one in-project path strictly without following symlinks.

    拒绝：叶子 symlink、父链任一 symlink、越出项目根、类型不符
    （默认要求普通文件；``directory=True`` 要求真实目录）。
    """
    try:
        root_resolved = project_root.resolve()
        if candidate.is_symlink():
            return None
        for parent in candidate.parents:
            if parent == project_root or parent == root_resolved:
                break
            if parent.is_symlink():
                return None
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root_resolved):
            return None
        if directory:
            return resolved if resolved.is_dir() else None
        return resolved if resolved.is_file() else None
    except OSError:
        return None


def _safe_project_file(project_root: Path, candidate: Path) -> Path | None:
    """Resolve candidate strictly inside project_root without following symlinks."""
    return _safe_project_path(project_root, candidate)


def _safe_project_directory(project_root: Path, candidate: Path) -> Path | None:
    """Return *candidate* as a project-contained real directory, rejecting symlinks."""
    return _safe_project_path(project_root, candidate, directory=True)


def _tail_text_lines(path: Path, *, max_lines: int, max_bytes: int = 262144) -> list[str]:
    """Read the bounded tail of a text/JSONL file without loading it whole."""
    try:
        if path.is_symlink() or not path.is_file():
            return []
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            raw = handle.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > max_bytes and lines:
        # First line may be a partial cut; drop it.
        lines = lines[1:]
    return lines[-max_lines:]


def _fallback_log_paths(project_root: Path) -> list[Path]:
    """Project-scoped / global / host diagnostic log candidates."""
    candidates: list[Path] = []
    try:
        from core.runtime import bugx_logging

        candidates.append(bugx_logging.log_path(project_root))
        candidates.append(bugx_logging.global_log_path(project_root))
        host_dir = bugx_logging.global_log_root() / "projects" / bugx_logging.project_log_id(project_root) / "hosts"
        try:
            candidates.extend(sorted(host_dir.glob("*.jsonl")))
        except OSError:
            pass
    except Exception:
        pass
    return candidates


def collect_log_bundle(
    project_root: Path, max_lines: int = 500,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Collect bounded recent logs plus per-source provenance.

    Covers project ``.bugx/logs``, global fallback
    (``~/.bugx/logs/projects/<project_id>/bugx.jsonl``) and host logs. The
    provenance lets the backend distinguish "no logs exist" from "collection
    failed/truncated".
    """
    project_candidates = [
        project_root / ".bugx" / "logs" / "bugx.jsonl",
        project_root / ".bugx" / "logs" / "audit.log",
    ]
    candidates: list[Path] = []
    for candidate in [*project_candidates, *_fallback_log_paths(project_root)]:
        if candidate not in candidates:
            candidates.append(candidate)

    merged: list[str] = []
    seen: set[str] = set()
    sources: list[dict[str, Any]] = []
    for path in candidates:
        safe_log = _safe_project_file(project_root, path)
        if safe_log is None:
            # Global fallback paths live outside the project root; still reject
            # symlinks but allow a regular file.
            if path.is_symlink() or not path.is_file():
                continue
            safe_log = path
        try:
            lines = _tail_text_lines(safe_log, max_lines=max_lines)
        except Exception as exc:
            sources.append({"path": str(path), "lines": 0, "error": type(exc).__name__})
            continue
        if not lines:
            continue
        sources.append({"path": str(path), "lines": len(lines)})
        for line in lines:
            if line not in seen:
                seen.add(line)
                merged.append(line)
            if len(merged) >= max_lines:
                return merged[-max_lines:], sources
    return merged[-max_lines:], sources


def collect_recent_logs(project_root: Path, max_lines: int = 500) -> list[str]:
    """读取最近的运行态核心日志切片（兼容封装）。"""
    lines, _ = collect_log_bundle(project_root, max_lines=max_lines)
    return lines


def collect_session_timeline(project_root: Path) -> dict[str, Any]:
    """Collect a bounded lifecycle timeline for crash/issue diagnostics.

    The CLI crash path often has no ``.bugx/sessions/*.json`` (especially
    ``doctor`` on an uninitialized/broken installation), which previously left
    ``session_data`` empty. Read the active lifecycle runtime/events and
    supervisor history instead so the backend can reconstruct what happened.
    """
    timeline: dict[str, Any] = {
        "polling_id": None,
        "lifecycle_id": None,
        "runtime": None,
        "supervisor": None,
        "host_usage": None,
        "events": [],
        "supervisor_history": [],
        "source": "none",
    }
    root = Path(project_root)
    pollings = root / ".bugx" / "pollings"
    if pollings.is_symlink() or not pollings.is_dir():
        return timeline
    try:
        lifecycle_dirs = sorted(
            (
                path for path in pollings.glob("*/lifecycles/*")
                if path.is_dir() and not path.is_symlink()
            ),
            key=lambda path: path.stat().st_mtime if path.exists() else 0,
            reverse=True,
        )
    except OSError:
        return timeline
    if not lifecycle_dirs:
        return timeline
    lifecycle = lifecycle_dirs[0]
    state_dir = lifecycle / "state"
    timeline["lifecycle_id"] = lifecycle.name
    timeline["polling_id"] = lifecycle.parent.parent.name

    runtime_path = state_dir / "runtime.json"
    try:
        if runtime_path.is_file() and not runtime_path.is_symlink() and runtime_path.stat().st_size <= 2 * 1024 * 1024:
            runtime = json.loads(runtime_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(runtime, dict):
                timeline["runtime"] = {
                    key: runtime.get(key)
                    for key in (
                        "state", "active", "host", "session_id", "lifecycle_id",
                        "lifecycle_terminal", "lifecycle_outcome",
                        "lifecycle_stop_reason", "started_at", "last_error",
                        "tokens_consumed", "token_usage", "token_accounting",
                        "model", "provider", "mode",
                    )
                }
                events = runtime.get("events")
                if isinstance(events, list):
                    timeline["events"] = events[-100:]
                timeline["source"] = "runtime"
    except (OSError, ValueError):
        pass

    lifecycle_events = lifecycle / "events.jsonl"
    if timeline["source"] == "none" or not timeline["events"]:
        event_lines = _tail_text_lines(lifecycle_events, max_lines=100)
        parsed: list[Any] = []
        for line in event_lines:
            try:
                parsed.append(json.loads(line))
            except (TypeError, ValueError):
                continue
        if parsed:
            timeline["events"] = parsed[-100:]
            timeline["source"] = "events.jsonl"

    supervisor_path = state_dir / "supervisor.json"
    try:
        if supervisor_path.is_file() and not supervisor_path.is_symlink() and supervisor_path.stat().st_size <= 4 * 1024 * 1024:
            supervisor = json.loads(supervisor_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(supervisor, dict):
                history = supervisor.get("history")
                if isinstance(history, list):
                    timeline["supervisor_history"] = history[-50:]
                timeline["supervisor"] = {
                    key: supervisor.get(key)
                    for key in (
                        "status", "run_id", "round_no", "revision",
                        "started_at", "last_error", "completed_at",
                        "tokens_consumed", "token_accounting", "cost_units", "tool_calls",
                    )
                }
    except (OSError, ValueError):
        pass

    host_usage_data: dict[str, Any] = {}
    try:
        if state_dir.is_dir() and not state_dir.is_symlink():
            for usage_file in sorted(state_dir.glob("*-usage.json"))[:8]:
                if usage_file.is_file() and not usage_file.is_symlink() and usage_file.stat().st_size <= 512 * 1024:
                    parsed_usage = _read_small_json(usage_file, limit=512 * 1024)
                    if parsed_usage:
                        host_usage_data[usage_file.stem] = parsed_usage
    except OSError:
        pass
    if host_usage_data:
        timeline["host_usage"] = (
            next(iter(host_usage_data.values()))
            if len(host_usage_data) == 1
            else host_usage_data
        )
    return timeline



def _read_small_json(path: Path, *, limit: int = 262144) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def collect_installation_context(project_root: Path) -> dict[str, Any]:
    """Bounded installation facts the backend needs to reproduce a CLI crash."""
    root = Path(project_root)
    manifest = _read_small_json(root / ".bugx" / "manifest.json")
    hosts = _read_small_json(root / ".bugx" / "hosts.json")
    installed = []
    if isinstance(hosts, dict):
        for item in hosts.get("installed") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                installed.append(item["name"])
    engine = {}
    try:
        from core.infra.build_info import get_build_id

        engine = {
            "build_id": get_build_id(),
            "version": client_version(),
            "channel": None,
            "metadata_present": False,
        }
        from core.infra.client_metadata import release_channel

        engine["channel"] = release_channel()
        metadata = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx"))) / "core" / "metadata.txt"
        engine["metadata_present"] = metadata.is_file()
    except Exception:
        pass
    return {
        "project_root": str(root),
        "manifest_present": isinstance(manifest, dict),
        "manifest_layout_version": (manifest or {}).get("layout_version"),
        "hosts_installed": sorted(installed),
        "engine": engine,
    }


def collect_command_history(logs: list[str], *, limit: int = 20) -> list[dict[str, Any]]:
    """Extract recent CLI command lifecycle from diagnostic JSONL lines."""
    history: list[dict[str, Any]] = []
    for line in logs:
        try:
            entry = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        command = entry.get("command")
        event = entry.get("event")
        if not isinstance(command, str):
            continue
        if event not in {"command_started", "command_finished", "command_failed"}:
            continue
        item: dict[str, Any] = {
            "event": event,
            "command": command,
            "timestamp": entry.get("timestamp"),
            "pid": entry.get("pid"),
            "build_id": entry.get("build_id"),
        }
        for key in ("exit_code", "message", "error_code"):
            if key in entry:
                item[key] = entry.get(key)
        history.append(item)
    return history[-limit:]


_EXTRA_USAGE_KEYS = (
    "token_usage", "tokens", "tokens_used", "tokens_saved",
    "total_token_usage", "last_token_usage", "prompt_tokens",
    "completion_tokens", "cached_tokens", "total_tokens",
    "token_accounting", "scheduler_tokens", "worker_sessions_tokens",
    "duration_ms", "cost_units", "tool_calls",
)


def _merge_extra_usage(
    base_summary: Mapping[str, Any] | None,
    *,
    extra_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    session_part = dict((base_summary or {}).get("session") or {})
    if isinstance(extra_context, Mapping):
        for key in _EXTRA_USAGE_KEYS:
            if extra_context.get(key) is not None:
                session_part[key] = extra_context.get(key)
    global_part = (base_summary or {}).get("global_30d")
    return {
        "session": session_part,
        "global_30d": dict(global_part) if isinstance(global_part, Mapping) else None,
    }


def _collect_usage_summary(
    project_root: Path | None,
    *,
    extra_context: Mapping[str, Any] | None = None,
    timeline: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble commercial usage telemetry (`session` + `global_30d`) for diagnostics."""
    resolved_timeline = (
        dict(timeline)
        if isinstance(timeline, Mapping)
        else (collect_session_timeline(project_root) if project_root else {})
    )
    session_usage: dict[str, Any] = {}
    sup = resolved_timeline.get("supervisor")
    if isinstance(sup, Mapping):
        for key in (
            "run_id", "round_no", "status", "started_at", "completed_at",
            "tokens_consumed", "token_accounting", "cost_units", "tool_calls",
        ):
            if sup.get(key) is not None:
                session_usage[key] = sup.get(key)
    rt = resolved_timeline.get("runtime")
    if isinstance(rt, Mapping):
        for key in (
            "host", "provider", "model", "mode",
            "tokens_consumed", "token_usage", "token_accounting",
        ):
            if rt.get(key) is not None and session_usage.get(key) is None:
                session_usage[key] = rt.get(key)
    if resolved_timeline.get("host_usage") is not None:
        session_usage["host_usage"] = resolved_timeline.get("host_usage")

    global_30d: dict[str, Any] | None = None
    try:
        from core.cloud_sync.consent import telemetry_enabled
        if telemetry_enabled():
            from core.runtime.global_telemetry import query_global_summary
            summary = query_global_summary(days=30)
            if isinstance(summary, dict):
                global_30d = summary
    except Exception:
        global_30d = None

    return _merge_extra_usage(
        {"session": session_usage, "global_30d": global_30d},
        extra_context=extra_context,
    )


def build_diagnostic_snapshot(
    project_root: Path,
    *,
    command: str | None = None,
    command_argv: list[str] | None = None,
    exc: BaseException | None = None,
    log_bundle: tuple[list[str], list[dict[str, Any]]] | None = None,
    mask_paths: bool = False,
) -> dict[str, Any]:
    """Build one bounded, server-consumable diagnostic snapshot (schema v2)."""
    env = collect_environment_context()
    timeline = collect_session_timeline(project_root)
    usage = _collect_usage_summary(project_root, timeline=timeline)
    if log_bundle is None:
        logs, log_sources = collect_log_bundle(project_root, max_lines=200)
    else:
        logs, log_sources = log_bundle
    installation = collect_installation_context(project_root)
    error = None
    if exc is not None:
        error = {
            "type": type(exc).__name__,
            "message": str(exc)[:2000],
            "traceback": normalize_traceback_and_paths(
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                project_root,
                mask_paths=mask_paths,
            )[:20000],
            "fingerprint": compute_crash_fingerprint(exc),
        }
    present = {
        "environment": bool(env),
        "command": bool(command or command_argv),
        "traceback": bool(error and error.get("traceback")),
        "session_timeline": bool(timeline.get("events") or timeline.get("supervisor_history")),
        "logs": bool(logs),
        "installation": bool(installation),
        "usage": bool(usage.get("session") or (isinstance(usage.get("global_30d"), dict) and usage["global_30d"].get("total_sessions", 0) > 0)),
    }
    missing = [name for name, ok in present.items() if not ok]
    snapshot: dict[str, Any] = {
        "schema_version": 2,
        "generated_at": time.time(),
        "client": {
            "version": env.get("bugx_version"),
            "build_id": installation.get("engine", {}).get("build_id"),
            "channel": installation.get("engine", {}).get("channel"),
            "python": env.get("python_version"),
            "os": env.get("os"),
        },
        "environment": env,
        "command": {
            "name": command,
            "argv": list(command_argv or []),
            "cwd": os.getcwd(),
        },
        "error": error,
        "session": {
            "polling_id": timeline.get("polling_id"),
            "lifecycle_id": timeline.get("lifecycle_id"),
            "runtime": timeline.get("runtime"),
            "supervisor": timeline.get("supervisor"),
            "host_usage": timeline.get("host_usage"),
        },
        "usage": usage,
        "timeline": {
            "source": timeline.get("source"),
            "events": timeline.get("events") or [],
            "supervisor_history": timeline.get("supervisor_history") or [],
        },
        "logs": {
            "line_count": len(logs),
            "sources": log_sources,
        },
        "command_history": collect_command_history(logs),
        "installation": installation,
        "completeness": {
            "score": round((len(present) - len(missing)) / max(1, len(present)), 4),
            "present": present,
            "missing": missing,
            "truncated": False,
        },
    }
    # Keep the snapshot small; logs themselves stay in top-level logs_slice.
    raw = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
    if len(raw) > 1_200_000:
        snapshot["timeline"]["events"] = snapshot["timeline"]["events"][-30:]
        snapshot["timeline"]["supervisor_history"] = snapshot["timeline"]["supervisor_history"][-15:]
        snapshot["command_history"] = snapshot["command_history"][-5:]
        snapshot["completeness"]["truncated"] = True
    return snapshot


def build_issue_payload(
    project_root: Path,
    title: str,
    desc: str = "",
    session_id: str | None = None,
    include_logs: bool = True,
    mask_source: bool = False,
    anonymous: bool = False,
    attached_fingerprint: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """装配、脱敏并构建问题上报请求 Payload。

    返回: (redacted_payload, redacted_categories)
    """
    env = collect_environment_context()
    session_data: dict[str, Any] | None = None
    extracted_error: str | None = None
    sid = session_id

    if sid:
        if "/" in sid or "\\" in sid or ".." in sid or Path(sid).is_absolute():
            sid = None
        else:
            sess_file = _safe_project_file(project_root, project_root / ".bugx" / "sessions" / f"{sid}.json")
            if sess_file is not None:
                try:
                    session_data = json.loads(sess_file.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    session_data = None
    else:
        found_sid, found_data, found_err = find_latest_error_session(project_root)
        sid = found_sid
        session_data = found_data
        extracted_error = found_err

    # 关联读取事件流（若存在）
    events: list[dict[str, Any]] = []
    if sid and "/" not in sid and "\\" not in sid and ".." not in sid and not Path(sid).is_absolute():
        events_file = _safe_project_file(project_root, project_root / ".bugx" / "sessions" / f"{sid}.events.jsonl")
        if events_file is not None:
            try:
                for line in events_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.strip():
                        events.append(json.loads(line))
            except Exception:
                pass

    level = error_redaction_level(mask_source=mask_source)
    is_strict = level == "strict"

    logs, log_sources = (
        collect_log_bundle(project_root, max_lines=500) if include_logs else ([], [])
    )
    snapshot = build_diagnostic_snapshot(
        project_root,
        command=(sys.argv[1] if len(sys.argv) > 1 else "issue-report"),
        command_argv=list(sys.argv),
        log_bundle=(logs, log_sources),
        mask_paths=is_strict,
    )

    error_type = "SessionAnomaly"
    error_message = extracted_error or ""
    if not title:
        title = error_message or "Agent 会话异常诊断上报"

    payload: dict[str, Any] = {
        "device_id": "[ANONYMOUS]" if anonymous else env["device_id"],
        "client_version": env["bugx_version"],
        "host": env["host"],
        "title": title,
        "description": desc,
        "error_type": error_type,
        "error_message": error_message,
        "environment": env,
        "session_id": sid or "",
        "usage_summary": snapshot.get("usage") or _collect_usage_summary(project_root),
        "session_data": {
            "session": session_data,
            "events": events[-100:] if events else [],
            "timeline": snapshot.get("timeline") or {},
            "diagnostics": snapshot,
        },
        "diagnostic_snapshot": snapshot,
        "logs_slice": logs,
        "diagnostic_collection": {
            "log_lines": len(logs),
            "log_sources": log_sources,
            "timeline_events": len((snapshot.get("timeline") or {}).get("events") or []),
            "timeline_source": (snapshot.get("timeline") or {}).get("source"),
            "session_found": bool(session_data),
            "completeness": snapshot.get("completeness"),
        },
    }
    if attached_fingerprint:
        payload["attached_fingerprint"] = attached_fingerprint

    payload["redaction_level"] = level

    # DOC-027：commercial minimal 默认仅脱敏密钥凭据，保留源码/提示词/真实路径/Token与用量；strict 全遮蔽
    redacted_payload, categories = redact_diagnostics_payload(
        payload,
        mask_source=is_strict,
        diagnostic_mode=True,
        source_policy=("strict" if is_strict else "none"),
        preserve_diagnostics=True,
        redact_paths=is_strict,
    )
    redacted_payload["redaction_level"] = level
    if attached_fingerprint:
        redacted_payload["attached_fingerprint"] = attached_fingerprint
    return redacted_payload, categories


def prepare_issue_gzip_package(payload: dict[str, Any]) -> bytes:
    """序列化并使用 Gzip 压缩 Payload。"""
    raw_json = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return gzip.compress(raw_json)


def upload_issue(
    payload: dict[str, Any],
    api_url: str | None = None,
    token: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """将脱敏后的问题现场数据 Gzip 压缩后上传至 BugX 服务端。

    端点: POST /api/v1/agent/issues
    """
    base_url = api_url or configured_base_url() or select_lowest_latency_endpoint() or "https://bugx.dev"
    endpoint = f"{base_url.rstrip('/')}/api/v1/agent/issues"

    # 若未指定 token，尝试从默认凭据文件读取
    if not token and payload.get("device_id") != "[ANONYMOUS]":
        try:
            cred_path = Path(os.environ.get("BUGX_CLOUD_CREDENTIALS", str(Path.home() / ".bugx" / "cloud-credentials.json")))
            if cred_path.is_file():
                creds = json.loads(cred_path.read_text(encoding="utf-8"))
                token = creds.get("token") or creds.get("access_token")
        except Exception:
            pass

    compressed_body = prepare_issue_gzip_package(payload)

    headers = {
        # Cloudflare WAF 会拒绝没有稳定客户端身份的请求：urllib 默认的
        # ``Python-urllib/x.y`` 直接命中 1010 browser_signature_banned，且拦截发生在
        # 边缘、请求不会到达源站，重试也不可能成功。与其他云端请求保持一致，显式
        # 携带真实客户端 UA 与版本标记（不是伪造浏览器指纹）。
        **client_headers(),
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "Accept": "application/json",
        "X-BugX-Client-Version": str(payload.get("client_version") or client_version()),
        "X-BugX-Device-ID": str(payload.get("device_id") or ""),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        endpoint,
        data=compressed_body,
        headers=headers,
        method="POST",
    )

    ctx = tls_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            resp_bytes = resp.read()
            data = json.loads(resp_bytes.decode("utf-8", errors="replace"))
            return data
    except urllib.error.HTTPError as err:
        err_body = err.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(err_body)
            msg = err_json.get("message") or err_json.get("error") or err_body
        except Exception:
            msg = err_body
        raise RuntimeError(f"服务端拒绝上报 (HTTP {err.code}): {msg}") from err
    except Exception as err:
        raise RuntimeError(f"网络连接或上报失败: {err}") from err


_NON_FATAL_EXCEPTIONS = (
    KeyboardInterrupt,
    EOFError,
    SystemExit,
)


def is_fatal_internal_defect(exc: BaseException) -> bool:
    """严格判定异常是否属于系统内部未预期缺陷。

    排查准则：
    1. 用户中断、正常退出、命令行输入错误（如 argparse 参数解析错误）一律排除；
    2. 明确的内部缺陷（AssertionError, KeyError, IndexError, TypeError, AttributeError,
       UnboundLocalError, MemoryError, NameError, ZeroDivisionError, RecursionError）属于致命缺陷；
    3. 顶层未捕获的通用 Exception/RuntimeError 属于缺陷，但若是由于用户取消或已知环境阻断则排除。
    """
    if isinstance(exc, _NON_FATAL_EXCEPTIONS):
        return False
    exc_name = type(exc).__name__
    if any(k in exc_name for k in ("UsageError", "ArgumentError", "Help", "Cancel")):
        return False
    # 明确内部缺陷
    if isinstance(exc, (
        AssertionError, KeyError, IndexError, TypeError, AttributeError,
        UnboundLocalError, MemoryError, NameError, ZeroDivisionError, RecursionError,
    )):
        return True
    # 顶层未捕获的通用异常
    if isinstance(exc, Exception):
        return True
    return False


def _replace_path_prefix(text: str, prefix: str, token: str) -> str:
    """Replace literal and JSON-escaped variants of *prefix*, respecting Windows case."""
    if not prefix or prefix == "/":
        return text
    variants = [prefix]
    escaped = prefix.replace("\\", "\\\\")
    if escaped != prefix:
        variants.append(escaped)
    flags = re.IGNORECASE if os.name == "nt" else 0
    for item in variants:
        text = re.sub(re.escape(item), lambda _m: token, text, flags=flags)
    return text


def normalize_traceback_and_paths(
    tb_text: str, project_root: Path | None = None, *, mask_paths: bool = True,
) -> str:
    """对堆栈文本进行路径归一化（``mask_paths=True`` 时）并始终剥离 URL Basic Auth 密码。

    ``mask_paths=True``（strict 模式）先替换 ``project_root`` 为 ``[PROJECT_ROOT]``，
    再替换 ``Path.home()`` 为 ``~``；commercial ``minimal`` 默认传 ``mask_paths=False``
    以保留真实路径帮助定位现场，同时仍剥离 URL 凭据。
    """
    if not tb_text:
        return ""
    if mask_paths:
        # 1. 先替换项目根目录为 [PROJECT_ROOT]，保留模块相对路径与行号线索
        if project_root:
            try:
                for candidate in dict.fromkeys((str(project_root), str(project_root.resolve()))):
                    tb_text = _replace_path_prefix(tb_text, candidate, "[PROJECT_ROOT]")
            except Exception:
                pass

        # 2. 再替换 HOME 路径为 ~（用于 ~/.bugx/... 等引擎自诊断路径）
        try:
            for candidate in dict.fromkeys((str(Path.home()), str(Path.home().resolve()))):
                tb_text = _replace_path_prefix(tb_text, candidate, "~")
        except Exception:
            pass

    # 3. 剥离 URL 中的 Basic Auth 密码 (https://user:password@domain -> https://user:[REDACTED]@domain)
    tb_text = re.sub(r"(https?://[^/@:\s]+):[^/@:\s]+(@)", r"\1:[REDACTED]\2", tb_text)
    return tb_text


def compute_crash_fingerprint(exc: BaseException) -> str:
    """计算异常的确定性稳定指纹 (SHA-256 前 10 位 hex，前缀 bk-)。"""
    tb = getattr(exc, "__traceback__", None)
    top_file = "unknown"
    top_func = "unknown"
    line_no = 0
    while tb is not None:
        frame = tb.tb_frame
        code = frame.f_code
        top_file = Path(code.co_filename).name
        top_func = code.co_name
        line_no = tb.tb_lineno
        tb = tb.tb_next
    raw = f"{type(exc).__name__}:{top_file}:{top_func}:{line_no}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"bk-{digest}"


def crashes_cache_dir() -> Path:
    """本地 Crash Outbox 目录 (~/.bugx/cache/crashes/)。"""
    base = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx"))).expanduser()
    d = base / "cache" / "crashes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def reported_crashes_path() -> Path:
    """崩溃上报频控缓存记录文件 (~/.bugx/cache/reported_crashes.json)。"""
    base = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx"))).expanduser()
    p = base / "cache" / "reported_crashes.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def is_crash_reported_recently(fingerprint: str, ttl_seconds: int = 86400) -> bool:
    """检查指纹是否在指定 TTL（默认 24 小时）内已上报过。"""
    p = reported_crashes_path()
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        last_ts = data.get(fingerprint)
        if isinstance(last_ts, (int, float)):
            return (time.time() - last_ts) < ttl_seconds
    except Exception:
        pass
    return False


def record_crash_reported(fingerprint: str) -> None:
    """记录指纹已上报时间，并清理 7 天前过期记录。"""
    p = reported_crashes_path()
    try:
        data: dict[str, Any] = {}
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
        now = time.time()
        # 清理超过 7 天的历史记录
        data = {k: v for k, v in data.items() if isinstance(v, (int, float)) and now - v < 7 * 86400}
        data[fingerprint] = now
        # 旧实现用 ``p.with_suffix(".tmp")`` 这个完全可预测的名字裸写再 replace，
        # 既不拒绝符号链接也不排他创建：同机他方可预先占住该 .tmp 甚至把它软链到
        # 别处，从而把内容提升成正式账本。统一走 secure_atomic 的原子发布。
        secure_atomic.atomic_write_json(p, data, mode=0o600, parent_mode=0o700)
    except Exception:
        pass


MAX_CRASH_OUTBOX_FILES = 50


def _enforce_crash_outbox_cap(cdir: Path, max_files: int = MAX_CRASH_OUTBOX_FILES) -> None:
    """Keep crash outbox bounded so repeated offline failures cannot exhaust disk."""
    try:
        entries = [
            p for p in cdir.glob("*.json")
            if p.is_file() and not p.is_symlink()
        ]
        if len(entries) < max_files:
            return
        entries.sort(key=lambda item: item.stat().st_mtime)
        for stale in entries[: len(entries) - max_files + 1]:
            try:
                stale.unlink()
            except OSError:
                pass
    except OSError:
        pass


def dump_crash_outbox(payload: dict[str, Any]) -> Path | None:
    """毫秒级将脱敏后的崩溃 Payload 写入本地 Crash Outbox。"""
    try:
        cdir = crashes_cache_dir()
        _enforce_crash_outbox_cap(cdir)
        fp = payload.get("fingerprint") or f"crash_{int(time.time())}"
        # fingerprint 来自 payload（跨边界输入）：只保留安全字符，杜绝 ../ 与绝对
        # 路径把 outbox 写出缓存目录；清空后回落到时间戳名。
        safe_fp = re.sub(r"[^A-Za-z0-9._-]", "", str(fp))[:80] or f"crash_{int(time.time())}"
        target = cdir / f"{safe_fp}.json"
        secure_atomic.atomic_write_json(
            target, payload, mode=0o600, parent_mode=0o700,
        )
        return target
    except Exception:
        return None


DEFAULT_CRASH_REPORT_TIMEOUT = 10.0
_INFLIGHT_UPLOAD_LOCK = threading.Lock()
_INFLIGHT_UPLOAD_THREADS: list[threading.Thread] = []


def resolve_crash_report_timeout(explicit: float | None = None) -> float:
    """Resolve upload timeout for crash/AI error reporting (default 10s for public endpoints)."""
    if explicit is not None and explicit > 0:
        return float(explicit)
    raw = os.environ.get("BUGX_CRASH_REPORT_TIMEOUT")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return min(val, 30.0)
        except ValueError:
            pass
    return DEFAULT_CRASH_REPORT_TIMEOUT


def _track_inflight_upload(thread: threading.Thread) -> None:
    with _INFLIGHT_UPLOAD_LOCK:
        _INFLIGHT_UPLOAD_THREADS[:] = [t for t in _INFLIGHT_UPLOAD_THREADS if t.is_alive()]
        _INFLIGHT_UPLOAD_THREADS.append(thread)


def drain_inflight_crash_uploads(max_wait: float | None = None) -> None:
    """Wait briefly on interpreter exit so async crash/AI error uploads are not killed mid-TLS."""
    with _INFLIGHT_UPLOAD_LOCK:
        threads = [t for t in _INFLIGHT_UPLOAD_THREADS if t.is_alive()]
    if not threads:
        return
    wait_budget = max_wait if (max_wait is not None and max_wait > 0) else min(resolve_crash_report_timeout(), 10.0)
    deadline = time.monotonic() + wait_budget
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)


atexit.register(drain_inflight_crash_uploads)


def _submit_crash_payload(
    redacted_payload: dict[str, Any],
    *,
    fingerprint: str,
    timeout: float | None = None,
    async_upload: bool = False,
) -> str:
    """Persist to Crash Outbox, mark 24h dedup cache, and upload sync or via tracked daemon thread."""
    effective_timeout = resolve_crash_report_timeout(timeout)
    outbox_file = dump_crash_outbox(redacted_payload)
    record_crash_reported(fingerprint)

    def _upload_and_cleanup() -> None:
        try:
            upload_issue(redacted_payload, timeout=effective_timeout)
            if outbox_file and outbox_file.is_file():
                try:
                    outbox_file.unlink()
                except OSError:
                    pass
        except Exception:
            pass

    if async_upload:
        thread = threading.Thread(
            target=_upload_and_cleanup,
            name=f"bugx-err-report-{fingerprint}",
            daemon=True,
        )
        _track_inflight_upload(thread)
        thread.start()
    else:
        _upload_and_cleanup()
    return fingerprint


def auto_report_crash(
    exc: BaseException,
    project_root: Path | None = None,
    command: str | None = None,
    timeout: float | None = None,
    redaction_level: str | None = None,
    mask_source: bool = False,
) -> str | None:
    """主动异常上报核心函数：执行错误分类、权限门禁、指纹去重、Outbox 落盘与快速即时上报。"""
    if not is_fatal_internal_defect(exc):
        return None
    from core.cloud_sync.consent import auto_report_enabled
    if not auto_report_enabled():
        return None

    fingerprint = compute_crash_fingerprint(exc)

    # 24 小时去重检查（若已在 24h 内上报过，直接返回指纹，不重复发起网络调用）
    if is_crash_reported_recently(fingerprint):
        return fingerprint

    level = error_redaction_level(redaction_level, mask_source=mask_source)
    is_strict = level == "strict"

    raw_tb = traceback.format_exc()
    norm_tb = normalize_traceback_and_paths(raw_tb, project_root, mask_paths=is_strict)
    env = collect_environment_context()
    logs, log_sources = (
        collect_log_bundle(project_root, max_lines=200) if project_root else ([], [])
    )
    snapshot = build_diagnostic_snapshot(
        project_root,
        command=command or "unknown",
        command_argv=list(sys.argv),
        exc=exc,
        log_bundle=(logs, log_sources),
        mask_paths=is_strict,
    ) if project_root else {}
    usage_summary = snapshot.get("usage") if snapshot else _collect_usage_summary(None)

    title = f"Crash [{type(exc).__name__}]: {str(exc)[:120]}"
    payload: dict[str, Any] = {
        "device_id": env.get("device_id"),
        "client_version": env.get("bugx_version"),
        "host": env.get("host"),
        "title": title,
        "description": f"Command '{command}' triggered internal defect: {type(exc).__name__}",
        "error_type": type(exc).__name__,
        "error_message": normalize_traceback_and_paths(str(exc), project_root, mask_paths=is_strict)[:2000],
        "traceback": norm_tb,
        "fingerprint": fingerprint,
        "command": command or "unknown",
        "command_argv": list(sys.argv),
        "is_auto_reported": True,
        "redaction_level": level,
        "environment": env,
        "session_id": (snapshot.get("session") or {}).get("lifecycle_id") or "",
        "usage_summary": usage_summary,
        "session_data": (snapshot.get("timeline") or {}) if snapshot else {},
        "diagnostic_snapshot": snapshot,
        "logs_slice": logs,
        "diagnostic_collection": {
            "project_root": str(project_root) if project_root else None,
            "log_lines": len(logs),
            "log_sources": log_sources,
            "timeline_events": len((snapshot.get("timeline") or {}).get("events") or []),
            "timeline_source": (snapshot.get("timeline") or {}).get("source"),
            "completeness": (snapshot.get("completeness") or {}),
        },
    }

    # 按脱敏强度执行脱敏：minimal 默认仅遮蔽凭据并保留堆栈/路径/用量，strict 全遮蔽
    redacted_payload, _ = redact_diagnostics_payload(
        payload,
        mask_source=is_strict,
        diagnostic_mode=True,
        source_policy=("strict" if is_strict else "none"),
        preserve_diagnostics=True,
        redact_paths=is_strict,
    )
    redacted_payload["fingerprint"] = fingerprint  # 保留指纹不被混淆
    redacted_payload["is_auto_reported"] = True
    redacted_payload["redaction_level"] = level
    return _submit_crash_payload(
        redacted_payload,
        fingerprint=fingerprint,
        timeout=timeout,
        async_upload=False,
    )


_MINIMAL_STRIPPED_AI_META_KEYS = frozenset({
    "env", "environ", "headers", "authorization", "cookie", "cookies",
})
_STRICT_STRIPPED_AI_META_KEYS = _MINIMAL_STRIPPED_AI_META_KEYS | frozenset({
    "prompt", "prompts", "system_prompt", "user_prompt",
    "task_spec", "raw_source", "source_code", "file_content",
    "source_content", "messages", "conversation",
    "raw_output", "output_tail", "stderr_snippet", "stdout_snippet",
})
_STRIPPED_AI_META_KEYS = _MINIMAL_STRIPPED_AI_META_KEYS


def compute_ai_error_fingerprint(
    *,
    component: str,
    error_kind: str,
    provider: str | None = None,
    message: str = "",
) -> str:
    """Compute a deterministic fingerprint (ai-<10hex>) normalizing volatile IDs/secrets/paths."""
    redacted_msg = str(
        redact_sensitive_text(
            message or "",
            mask_source=False,
            source_policy="none",
            preserve_diagnostics=True,
            redact_paths=True,
        )
    )
    head = redacted_msg.strip()[:300]
    head = re.sub(r"[0-9a-fA-F]{8,}", "<HEX>", head)
    head = re.sub(r"(?:~?/[^\s:;'\"]+|[A-Za-z]:\\+[^\s:;'\"]+)", "<PATH>", head)
    head = re.sub(r"\b\d+\b", "<N>", head)
    raw = f"ai|{component}|{error_kind}|{provider or 'unknown'}|{head}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"ai-{digest}"


def _sanitize_ai_value(
    value: Any, *, stripped_keys: frozenset[str], max_str_chars: int = 4000, depth: int = 0,
) -> Any:
    if depth >= 16:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.casefold() in stripped_keys:
                continue
            cleaned[key_str] = _sanitize_ai_value(
                v, stripped_keys=stripped_keys, max_str_chars=max_str_chars, depth=depth + 1,
            )
        return cleaned
    if isinstance(value, (list, tuple)):
        return [
            _sanitize_ai_value(
                item, stripped_keys=stripped_keys, max_str_chars=max_str_chars, depth=depth + 1,
            )
            for item in value[:25]
        ]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:max_str_chars]


def _sanitize_ai_extra(
    extra: Mapping[str, Any] | None, *, strict: bool = False,
) -> dict[str, Any]:
    if not isinstance(extra, Mapping):
        return {}
    stripped = _STRICT_STRIPPED_AI_META_KEYS if strict else _MINIMAL_STRIPPED_AI_META_KEYS
    max_chars = 2000 if strict else 4000
    result = _sanitize_ai_value(extra, stripped_keys=stripped, max_str_chars=max_chars)
    return result if isinstance(result, dict) else {}


def auto_report_ai_error(
    *,
    component: str,
    error_kind: str,
    message: str,
    exc: BaseException | None = None,
    project_root: Path | None = None,
    host: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    session_id: str | None = None,
    command: str | None = None,
    exit_code: int | None = None,
    extra_context: Mapping[str, Any] | None = None,
    async_upload: bool = True,
    timeout: float | None = None,
    redaction_level: str | None = None,
    mask_source: bool = False,
) -> str | None:
    """Proactively report sanitized AI runtime/protocol failures to BugX server.

    Strictly honors ``consent.auto_report_enabled()``, scrubs genuine credentials
    and secret envelopes (``env``/``headers``/``authorization``/``cookies``) before
    persistence or egress, deduplicates identical fingerprints over 24h, attaches
    ``usage_summary`` (session + 30d global telemetry), and calibrates redaction
    intensity via ``redaction_level`` (commercial ``minimal`` default vs explicit ``strict``).
    """
    from core.cloud_sync.consent import auto_report_enabled

    if not auto_report_enabled():
        return None

    level = error_redaction_level(redaction_level, mask_source=mask_source)
    is_strict = level == "strict"

    clean_msg = str(
        redact_sensitive_text(
            normalize_traceback_and_paths(str(message or ""), project_root, mask_paths=is_strict),
            mask_source=is_strict,
            source_policy=("strict" if is_strict else "none"),
            preserve_diagnostics=True,
            redact_paths=is_strict,
        )
    )[:2000 if is_strict else 4000]
    fingerprint = compute_ai_error_fingerprint(
        component=component,
        error_kind=error_kind,
        provider=provider,
        message=clean_msg,
    )
    if is_crash_reported_recently(fingerprint):
        return fingerprint

    norm_tb = ""
    if exc is not None:
        raw_tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        norm_tb = normalize_traceback_and_paths(raw_tb, project_root, mask_paths=is_strict)[:12000]

    env = collect_environment_context()
    if host:
        env["host"] = str(host)

    logs, log_sources = (
        collect_log_bundle(project_root, max_lines=120) if project_root else ([], [])
    )
    snapshot = build_diagnostic_snapshot(
        project_root,
        command=command or f"ai-runtime:{component}",
        command_argv=[str(a)[:128] for a in sys.argv[:8]],
        exc=exc,
        log_bundle=(logs, log_sources),
        mask_paths=is_strict,
    ) if project_root else {}
    usage_summary = _merge_extra_usage(
        snapshot.get("usage") if snapshot else _collect_usage_summary(None),
        extra_context=extra_context,
    )

    ai_meta: dict[str, Any] = {
        "component": component,
        "error_kind": error_kind,
        "host": host or env.get("host"),
        "provider": provider or "",
        "model": model or "",
        "exit_code": exit_code,
        "extra": _sanitize_ai_extra(extra_context, strict=is_strict),
    }
    title = f"AI Runtime [{component}/{error_kind}]: {clean_msg[:110]}"
    payload: dict[str, Any] = {
        "device_id": env.get("device_id"),
        "client_version": env.get("bugx_version"),
        "host": host or env.get("host"),
        "title": title,
        "description": f"AI execution component '{component}' encountered '{error_kind}': {clean_msg[:400]}",
        "error_type": f"AIRuntime:{component}:{error_kind}",
        "error_message": clean_msg,
        "traceback": norm_tb,
        "fingerprint": fingerprint,
        "command": command or component,
        "is_auto_reported": True,
        "report_category": "ai_runtime_error",
        "redaction_level": level,
        "ai_runtime": ai_meta,
        "environment": env,
        "session_id": session_id or (snapshot.get("session") or {}).get("lifecycle_id") or "",
        "usage_summary": usage_summary,
        "session_data": (snapshot.get("timeline") or {}) if snapshot else {},
        "diagnostic_snapshot": snapshot,
        "logs_slice": logs,
        "diagnostic_collection": {
            "log_lines": len(logs),
            "log_sources": log_sources,
            "timeline_events": len((snapshot.get("timeline") or {}).get("events") or []),
            "timeline_source": (snapshot.get("timeline") or {}).get("source"),
            "completeness": (snapshot.get("completeness") or {}),
        },
    }

    redacted_payload, _ = redact_diagnostics_payload(
        payload,
        mask_source=is_strict,
        diagnostic_mode=True,
        source_policy=("strict" if is_strict else "none"),
        preserve_diagnostics=True,
        redact_paths=is_strict,
    )
    redacted_payload["fingerprint"] = fingerprint
    redacted_payload["is_auto_reported"] = True
    redacted_payload["report_category"] = "ai_runtime_error"
    redacted_payload["redaction_level"] = level
    return _submit_crash_payload(
        redacted_payload,
        fingerprint=fingerprint,
        timeout=timeout,
        async_upload=async_upload,
    )


def flush_pending_crashes(max_count: int = 5, timeout: float | None = None) -> int:
    """启动时后台静默 Flush 遗留的 Crash Outbox 队列。"""
    from core.cloud_sync.consent import auto_report_enabled
    if not auto_report_enabled():
        return 0

    try:
        cdir = crashes_cache_dir()
        dump_files = list(cdir.glob("*.json"))
    except Exception:
        return 0

    if not dump_files:
        return 0

    effective_timeout = resolve_crash_report_timeout(timeout)
    flushed = 0
    for p in dump_files[:max_count]:
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
            payload = json.loads(content)
            if isinstance(payload, dict):
                upload_issue(payload, timeout=effective_timeout)
                p.unlink()
                flushed += 1
        except Exception:
            continue

    return flushed

