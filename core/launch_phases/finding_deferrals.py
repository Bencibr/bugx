#!/usr/bin/env python3
"""DOC-20261130-K：未终态 Finding 的跨轮顺延（deferred）通道。

背景：finding 确认协议只有 confirmed/rejected 两个终态。多宿主共享 Round 时，
owner 缺席的未裁决候选只能二选一——永久阻塞结算，或强行驳回丢失真实发现。
本模块提供第三条合法路径：owner 显式顺延，结算不再被该候选阻塞，候选随
findings 快照顺延到下一轮继续裁决。

存储与完整性：
- 侧车文件 ``<lifecycle_root>/findings-deferrals.json``（锁 + 原子写），
  不写入已封章的 ``findings.json``（V2 seal 绑定内容哈希，事后写必拒）；
- 每条顺延绑定 finding 的 ``fingerprint`` + 「确认块内容摘要」——候选被重新
  裁决/改写后摘要失配，顺延自动失效（不能拿旧顺延掩盖新裁决）；
- 只允许对**非终态**（非 confirmed/rejected）候选顺延，终态不可顺延；
- 超过 ``MAX_DEFERRAL_AGE_SECONDS`` 自动失效（防「永久垃圾桶」），失效后
  重新按未终态候选阻塞结算并在输出中升级提示。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

try:
    from core import secure_atomic
except ImportError:  # pragma: no cover
    import core.secure_atomic as secure_atomic  # type: ignore

DEFERRAL_FILE_NAME = "findings-deferrals.json"
def _max_deferral_age() -> float:
    """顺延失效上限（天，可用 BUGX_DEFERRAL_MAX_AGE_DAYS 覆盖，默认 7）。"""
    import os
    try:
        days = float(os.environ.get("BUGX_DEFERRAL_MAX_AGE_DAYS", "7"))
    except (TypeError, ValueError):
        days = 7.0
    return max(0.5, min(days, 90.0)) * 24 * 3600.0


MAX_DEFERRAL_AGE_SECONDS = 7 * 24 * 3600.0
TERMINAL_CONFIRMATION_STATES = frozenset({"confirmed", "rejected"})


class DeferralError(ValueError):
    """顺延请求不合法（终态候选、指纹缺失、文件缺失等）。"""


def deferral_path(lifecycle_root: Path) -> Path:
    return Path(lifecycle_root) / DEFERRAL_FILE_NAME


def finding_binding(finding: Mapping[str, Any]) -> str:
    """确认块内容摘要：候选内容一变，旧顺延即失配（防掩盖新裁决）。"""
    body = {
        "fingerprint": str(finding.get("fingerprint") or finding.get("id") or ""),
        "confirmation": finding.get("confirmation") or {},
    }
    encoded = json.dumps(
        body, sort_keys=True, ensure_ascii=False, default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def confirmation_state(finding: Mapping[str, Any]) -> str:
    confirmation = finding.get("confirmation")
    if not isinstance(confirmation, Mapping):
        return "candidate"
    state = str(confirmation.get("state") or "candidate")
    return state


def load_deferrals(lifecycle_root: Path) -> dict[str, dict[str, Any]]:
    """读取顺延表；文件缺失/损坏返回空表（读侧 fail-open 无害：顺延只是
    豁免，读不到等于没有豁免——结算仍然按未终态候选阻塞，fail-closed）。"""
    path = deferral_path(lifecycle_root)
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    items = payload.get("findings") if isinstance(payload, Mapping) else None
    if not isinstance(items, Mapping):
        return {}
    return {
        str(key): dict(value)
        for key, value in items.items()
        if isinstance(value, Mapping)
    }


def set_deferral(
    lifecycle_root: Path,
    finding: Mapping[str, Any],
    *,
    reason: str,
    round_no: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """登记一条顺延（锁内读改写）。终态候选/空理由直接拒绝。"""
    state = confirmation_state(finding)
    if state in TERMINAL_CONFIRMATION_STATES:
        raise DeferralError(
            f"终态 Finding（{state}）不可顺延；confirmed/rejected 已是终态"
        )
    fingerprint = str(finding.get("fingerprint") or finding.get("id") or "").strip()
    if not fingerprint:
        raise DeferralError("Finding 缺少 fingerprint/id，无法登记顺延")
    normalized_reason = str(reason or "").strip()
    if not normalized_reason:
        raise DeferralError("顺延必须提供 reason（审计留痕，禁止匿名顺延）")
    ts = time.time() if now is None else float(now)
    path = deferral_path(lifecycle_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    entry = {
        "fingerprint": fingerprint,
        "binding": finding_binding(finding),
        "reason": normalized_reason[:500],
        "deferred_at": ts,
        "round_no": int(round_no) if isinstance(round_no, int) else None,
    }
    with secure_atomic.file_lock(lock_path, shared=False, mode="wait", timeout=10.0):
        current = load_deferrals(lifecycle_root)
        current[fingerprint] = entry
        secure_atomic.atomic_write_json(
            path,
            {"schema_version": 1, "findings": current},
            mode=0o600, parent_mode=0o700, indent=None,
        )
    return entry


def active_deferral(
    finding: Mapping[str, Any],
    registry: Mapping[str, Mapping[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """返回该 finding 当前有效的顺延条目；失配/超龄返回 None。"""
    fingerprint = str(finding.get("fingerprint") or finding.get("id") or "").strip()
    entry = registry.get(fingerprint)
    if not isinstance(entry, Mapping):
        return None
    if str(entry.get("binding") or "") != finding_binding(finding):
        return None
    ts = time.time() if now is None else float(now)
    try:
        age = ts - float(entry.get("deferred_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > _max_deferral_age():
        return None
    return dict(entry)


def split_deferred(
    findings: Iterable[Mapping[str, Any]],
    registry: Mapping[str, Mapping[str, Any]],
    *,
    now: float | None = None,
) -> tuple[list[Mapping[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """把 findings 分成 (保留, 有效顺延, 超龄/失配而升级)。

    升级组 = 曾登记过顺延但已失效（超龄或内容变更）的候选——必须重新阻塞，
    并在结算输出中显式列出，防止「垃圾桶」。
    """
    ts = time.time() if now is None else float(now)
    kept: list[Mapping[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    escalated: list[dict[str, Any]] = []
    for finding in findings:
        fingerprint = str(
            finding.get("fingerprint") or finding.get("id") or ""
        ).strip()
        entry = registry.get(fingerprint)
        if not isinstance(entry, Mapping):
            kept.append(finding)
            continue
        active = active_deferral(finding, registry, now=ts)
        if active is not None:
            deferred.append(active)
            continue
        escalated.append(dict(entry))
        kept.append(finding)
    return kept, deferred, escalated
