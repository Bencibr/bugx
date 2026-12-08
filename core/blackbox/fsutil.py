#!/usr/bin/env python3
"""黑盒工件的受限路径与原子落盘工具。

所有 artifact 根目录必须位于调用方声明的项目/运行目录内；任何 `..`、
绝对路径逃逸或符号链接解析到根目录外的情况都直接拒绝，不做静默修正。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from core.blackbox.contracts import BlackboxError
from core.secure_atomic import atomic_write_json


def confined_path(root: str | Path, candidate: str | Path) -> Path:
    """把 candidate 约束在 root 内并返回绝对路径；越界即失败。"""
    base = Path(root).expanduser().resolve()
    raw = Path(candidate)
    target = raw if raw.is_absolute() else base / raw
    resolved = target.resolve()
    if resolved != base and base not in resolved.parents:
        raise BlackboxError(f"artifact path escapes the allowed root: {candidate}")
    return resolved


def ensure_dir(root: str | Path, relative: str | Path, *, mode: int = 0o700) -> Path:
    path = confined_path(root, relative)
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    current = path
    while current != Path(root).resolve() and current != current.parent:
        try:
            os.chmod(current, mode)
        except OSError:
            break
        current = current.parent
    return path


def write_json(root: str | Path, relative: str | Path, payload: Any) -> Path:
    path = confined_path(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, payload)
    return path


def write_text(root: str | Path, relative: str | Path, text: str) -> Path:
    path = confined_path(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def read_json(path: str | Path, *, limit: int = 8 * 1024 * 1024) -> Any:
    target = Path(path)
    size = target.stat().st_size
    if size > limit:
        raise BlackboxError(f"JSON artifact exceeds {limit} bytes: {target}")
    with target.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def read_text(path: str | Path, *, limit: int = 8 * 1024 * 1024) -> str:
    target = Path(path)
    size = target.stat().st_size
    if size > limit:
        raise BlackboxError(f"text artifact exceeds {limit} bytes: {target}")
    return target.read_text(encoding="utf-8")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def artifact_ref(root: str | Path, path: str | Path) -> dict[str, str]:
    base = Path(root).expanduser().resolve()
    target = Path(path).expanduser().resolve()
    if target != base and base not in target.parents:
        raise BlackboxError(f"artifact is outside the allowed root: {path}")
    return {"path": target.relative_to(base).as_posix(), "sha256": sha256_file(target)}
