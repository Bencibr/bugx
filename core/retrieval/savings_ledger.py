#!/usr/bin/env python3
"""进程内 token 节省账本，带 gortex 式诚实规则（DOC-011 D）。

只记录"检索/切片替代整文件读取"的节省，不记录整文件读取本身。三条规则
保证账本只会低估、不会虚报：

1. 每会话每文件最多计一次基线；
2. 单次调用最多计 8 个引用文件；
3. 没有新增文件就不记账（不产生零基线事件）。

账本作用域是**进程会话**：MCP server 进程重启后归零，不是持久化 KPI。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Iterable

TOKEN_BYTES_RATIO = 3.8
MAX_CITED_FILES_PER_CALL = 8
MAX_EVENTS = 10_000
SCOPE = "process_session"


def estimate_tokens(text: str) -> float:
    """Estimate tokens from UTF-8 bytes, matching the retrieval telemetry."""
    if not text:
        return 0.0
    return len(text.encode("utf-8")) / TOKEN_BYTES_RATIO


def _file_tokens(path: Path) -> float | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    return stat.st_size / TOKEN_BYTES_RATIO


def _resolve_path(path: str | Path, root: Path | None) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute() and root is not None:
        candidate = Path(root) / candidate
    return candidate


def _display_path(path: Path, root: Path | None) -> str:
    if root is not None:
        try:
            return path.resolve().relative_to(Path(root).resolve()).as_posix()
        except (OSError, ValueError):
            pass
    return path.as_posix()


class SavingsLedger:
    """Thread-safe, process-local savings ledger with once-per-file crediting."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._credited: dict[str, set[str]] = {}
        self._totals: dict[str, dict[str, float]] = {}
        self._per_tool: dict[str, dict[str, float]] = {}
        self._events: list[dict[str, Any]] = []

    def record_read(
        self,
        session: str,
        tool: str,
        returned_text: str,
        cited_paths: Iterable[str | Path],
        root: Path | None = None,
    ) -> float:
        """Book one read-family/retrieval call and return the saved tokens.

        Returns 0.0 when no new file is credited; such calls are not recorded,
        because their counterfactual was not measured.
        """
        returned = estimate_tokens(returned_text)
        with self._lock:
            credited = self._credited.setdefault(session, set())
            fresh: list[tuple[str, float]] = []
            seen: set[str] = set()
            root_resolved = Path(root).resolve() if root is not None else None
            for raw in cited_paths:
                resolved = _resolve_path(raw, root)
                if root_resolved is not None:
                    try:
                        resolved.resolve().relative_to(root_resolved)
                    except (OSError, ValueError):
                        continue
                display = _display_path(resolved, root)
                if display in credited or display in seen:
                    continue
                tokens = _file_tokens(resolved)
                if tokens is None:
                    continue
                seen.add(display)
                fresh.append((display, tokens))
                if len(fresh) >= MAX_CITED_FILES_PER_CALL:
                    break
            if not fresh:
                return 0.0
            counterfactual = sum(tokens for _, tokens in fresh)
            saved = max(0.0, counterfactual - returned)
            credited.update(display for display, _ in fresh)
            totals = self._totals.setdefault(
                session, {"calls": 0.0, "returned": 0.0, "saved": 0.0},
            )
            totals["calls"] += 1
            totals["returned"] += returned
            totals["saved"] += saved
            tool_totals = self._per_tool.setdefault(
                tool, {"calls": 0.0, "returned": 0.0, "saved": 0.0},
            )
            tool_totals["calls"] += 1
            tool_totals["returned"] += returned
            tool_totals["saved"] += saved
            self._events.append({
                "ts": time.time(),
                "session": session,
                "tool": tool,
                "returned_tokens": round(returned, 3),
                "counterfactual_tokens": round(counterfactual, 3),
                "saved_tokens": round(saved, 3),
                "paths": [display for display, _ in fresh],
            })
            if len(self._events) > MAX_EVENTS:
                del self._events[: len(self._events) - MAX_EVENTS]
            return saved

    def snapshot(self, session: str | None = None) -> dict[str, Any]:
        with self._lock:
            if session is None:
                totals = {"calls": 0.0, "returned": 0.0, "saved": 0.0}
                for value in self._totals.values():
                    for key in totals:
                        totals[key] += value[key]
                per_tool = {
                    name: dict(values) for name, values in sorted(self._per_tool.items())
                }
                sessions = len(self._totals)
            else:
                totals = dict(self._totals.get(
                    session, {"calls": 0.0, "returned": 0.0, "saved": 0.0},
                ))
                per_tool = {}
                sessions = 1 if session in self._totals else 0
            baseline = totals["returned"] + totals["saved"]
            return {
                "scope": SCOPE,
                "sessions": sessions,
                "calls_counted": int(totals["calls"]),
                "tokens_returned": round(totals["returned"], 3),
                "tokens_saved": round(totals["saved"], 3),
                "efficiency_ratio": (
                    round(totals["saved"] / baseline, 6) if baseline else 0.0
                ),
                "per_tool": {
                    name: {
                        "calls_counted": int(values["calls"]),
                        "tokens_returned": round(values["returned"], 3),
                        "tokens_saved": round(values["saved"], 3),
                    }
                    for name, values in per_tool.items()
                },
            }

    def clear(self) -> None:
        with self._lock:
            self._credited.clear()
            self._totals.clear()
            self._per_tool.clear()
            self._events.clear()


_LEDGER = SavingsLedger()


def record_retrieval_savings(
    session: str,
    tool: str,
    returned_text: str,
    cited_paths: Iterable[str | Path],
    root: Path | None = None,
) -> float:
    return _LEDGER.record_read(session, tool, returned_text, cited_paths, root=root)


def savings_snapshot(session: str | None = None) -> dict[str, Any]:
    return _LEDGER.snapshot(session)


def clear_savings_ledger() -> None:
    _LEDGER.clear()


__all__ = [
    "MAX_CITED_FILES_PER_CALL",
    "SCOPE",
    "SavingsLedger",
    "clear_savings_ledger",
    "estimate_tokens",
    "record_retrieval_savings",
    "savings_snapshot",
]
