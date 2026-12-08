#!/usr/bin/env python3
"""可恢复会话日志：`session.jsonl` 链式哈希。

每条记录绑定上一条的 SHA-256；恢复时只接受从 seq=1 开始且 prev_sha 连续
的有效前缀，尾部损坏直接截断到最后有效记录。断点只落在"已观测"的安全点，
调用方恢复写操作前必须重新获得授权。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from core.blackbox.contracts import (
    SCHEMA_SESSION,
    BlackboxError,
    session_entry_sha,
    utc_now,
    validate_session_entry,
)

ZERO_SHA = "0" * 64


def _path(out_dir: str | Path) -> Path:
    directory = Path(out_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "session.jsonl"


def _read_valid(path: Path) -> tuple[list[dict[str, Any]], bool]:
    entries: list[dict[str, Any]] = []
    truncated = False
    if not path.is_file():
        return entries, truncated
    previous = ZERO_SHA
    for index, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            validate_session_entry(entry, seq=index, prev_sha=previous)
        except (json.JSONDecodeError, BlackboxError):
            truncated = True
            break
        entries.append(entry)
        previous = session_entry_sha(entry)
    return entries, truncated


def append(
    out_dir: str | Path,
    *,
    step: dict[str, Any],
    observation: dict[str, Any],
    status: str = "ok",
) -> dict[str, Any]:
    """追加一条会话记录并返回它。尾部损坏会先截断到最后有效记录。"""
    path = _path(out_dir)
    entries, truncated = _read_valid(path)
    if truncated:
        path.write_text(
            "".join(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n" for item in entries),
            encoding="utf-8",
        )
    seq = len(entries) + 1
    prev_sha = session_entry_sha(entries[-1]) if entries else ZERO_SHA
    entry = {
        "schema_version": SCHEMA_SESSION,
        "seq": seq,
        "prev_sha": prev_sha,
        "ts": utc_now(),
        "step": step,
        "observation": observation,
        "status": status,
    }
    validate_session_entry(entry, seq=seq, prev_sha=prev_sha)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return entry


def load(out_dir: str | Path) -> dict[str, Any]:
    """读取有效前缀；返回最后观测点与截断标记。"""
    path = _path(out_dir)
    entries, truncated = _read_valid(path)
    return {
        "schema_version": SCHEMA_SESSION,
        "out_dir": str(path.parent),
        "entries": entries,
        "valid_entries": len(entries),
        "truncated": truncated,
        "last": entries[-1] if entries else None,
        "resume_at": entries[-1]["observation"] if entries else None,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
