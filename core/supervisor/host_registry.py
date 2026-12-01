#!/usr/bin/env python3
"""Multi-host membership registry, protocol compatibility, and elastic quota."""

from __future__ import annotations

import json
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from core import secure_atomic
from core.supervisor.supervisor_models import (
    WorkspacePathError,
    has_lexical_symlink,
)
from core.supervisor_types.exceptions import SupervisorError
from core.supervisor_types.target_fingerprint import process_start_token

SUPERVISOR_PROTOCOL_VERSION = 1
DEFAULT_HOST_TTL_SECONDS = 30.0
MAX_MULTI_HOST_PULL_BURST = 2
HOSTS_FILENAME = "hosts.json"
SUPERVISOR_LOCK_FILENAME = "supervisor.json.lock"

# DOC-20261130-H：宿主注册表有界化。历史缺陷：registry 只增不删（实测 657 条、
# 最老心跳 14.7 小时、active_domain 全空），"谁在挖"视图彻底失效。规则：
# offline 且超过保留期即删除；总数超上限时按心跳最旧淘汰；active 与当前
# host 永不淘汰。
HOST_PRUNE_AFTER_SECONDS = 600.0
MAX_HOST_ENTRIES = 128
# claim 通道注册的宿主没有真实 PID：TTL 必须显著长于 worker 心跳节奏，
# 否则条目会先于 claim 租约过期而被判 offline，触发 host_offline_reclaimed 误杀。
HOST_CLAIM_TTL_SECONDS = 900.0


def prune_hosts_unlocked(
    hosts: dict[str, dict[str, Any]],
    now: float,
    *,
    keep: str | None = None,
) -> list[str]:
    """删除离线过期条目并维持注册表上界；返回被删除的 host_id 列表。"""
    removed: list[str] = []
    for host_id, entry in list(hosts.items()):
        if host_id == keep:
            continue
        if not isinstance(entry, dict):
            hosts.pop(host_id, None)
            removed.append(host_id)
            continue
        if str(entry.get("state") or "") == "active":
            continue
        last_hb = entry.get("last_heartbeat_at")
        try:
            age = float(now) - float(last_hb)
        except (TypeError, ValueError):
            age = None
        if age is None or age > HOST_PRUNE_AFTER_SECONDS:
            hosts.pop(host_id, None)
            removed.append(host_id)
    if len(hosts) > MAX_HOST_ENTRIES:
        candidates = sorted(
            (
                host_id for host_id in hosts
                if host_id != keep
                and str(hosts[host_id].get("state") or "") != "active"
            ),
            key=lambda host_id: _host_heartbeat_epoch(hosts[host_id]),
        )
        for host_id in candidates:
            if len(hosts) <= MAX_HOST_ENTRIES:
                break
            hosts.pop(host_id, None)
            removed.append(host_id)
    return removed


def prune_stale_hosts(
    state_root: Path,
    *,
    now: float | None = None,
    keep: str | None = None,
) -> list[str]:
    """锁内清除离线超保留期条目并落盘；返回被删除的 host_id 列表。"""
    ts = time.time() if now is None else float(now)
    with _supervisor_state_lock(state_root):
        hosts = load_hosts_unlocked(state_root)
        removed = prune_hosts_unlocked(hosts, ts, keep=keep)
        if removed:
            save_hosts_unlocked(state_root, hosts)
    return removed


def _host_heartbeat_epoch(entry: Mapping[str, Any]) -> float:
    try:
        return float(entry.get("last_heartbeat_at") or 0.0)
    except (TypeError, ValueError):
        return 0.0

class HostProtocolMismatch(SupervisorError):
    """Raised when a joining host uses an incompatible supervisor protocol version."""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def hosts_file_path(state_root: Path) -> Path:
    return state_root / HOSTS_FILENAME


@contextmanager
def _supervisor_state_lock(state_root: Path, timeout: float = 10.0) -> Iterator[None]:
    """Acquire the same supervisor.json.lock used by AuditSupervisor."""
    lock_path = state_root / SUPERVISOR_LOCK_FILENAME
    try:
        with secure_atomic.file_lock(lock_path, shared=False, mode="wait", timeout=max(0.0, timeout)):
            yield
    except TimeoutError as exc:
        raise TimeoutError(f"Host registry lock acquisition exceeded {timeout:.3g}s: {lock_path}") from exc
    except secure_atomic.AtomicWriteError as exc:
        raise WorkspacePathError(f"拒绝使用符号链接或无效 Supervisor 锁: {lock_path}") from exc


def load_hosts_unlocked(state_root: Path) -> dict[str, dict[str, Any]]:
    path = hosts_file_path(state_root)
    if path.is_symlink() or has_lexical_symlink(state_root, path):
        raise WorkspacePathError(f"拒绝读取符号链接宿主注册表: {path}")
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, Mapping):
        return {}
    hosts = raw.get("hosts")
    if not isinstance(hosts, Mapping):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for host_id, entry in hosts.items():
        if isinstance(host_id, str) and host_id.strip() and isinstance(entry, Mapping):
            result[host_id] = dict(entry)
    return result


def save_hosts_unlocked(state_root: Path, hosts: Mapping[str, Mapping[str, Any]]) -> None:
    path = hosts_file_path(state_root)
    if path.is_symlink() or has_lexical_symlink(state_root, path):
        raise WorkspacePathError(f"拒绝写入符号链接宿主注册表: {path}")
    payload = {
        "schema_version": 1,
        "protocol_version": SUPERVISOR_PROTOCOL_VERSION,
        "updated_at": time.time(),
        "hosts": {k: dict(v) for k, v in sorted(hosts.items())},
    }
    secure_atomic.atomic_write_json(path, payload)


def scavenge_hosts_unlocked(
    hosts: dict[str, dict[str, Any]],
    now: float,
) -> list[str]:
    """Mark timed-out or dead-PID hosts as offline and return newly offlined host_ids."""
    newly_offline: list[str] = []
    for host_id, entry in list(hosts.items()):
        state = str(entry.get("state") or "offline")
        if state not in {"active", "draining"}:
            continue
        ttl = entry.get("lease_ttl_seconds")
        ttl_val = float(ttl) if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ttl > 0 else DEFAULT_HOST_TTL_SECONDS
        last_hb = entry.get("last_heartbeat_at")
        expired = (
            not isinstance(last_hb, (int, float))
            or isinstance(last_hb, bool)
            or (now - float(last_hb)) > ttl_val
        )
        pid = entry.get("pid")
        pid_dead = False
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            if not _pid_alive(pid):
                pid_dead = True
            else:
                recorded_token = entry.get("process_start_token")
                if isinstance(recorded_token, str) and recorded_token:
                    current_token = process_start_token(pid)
                    if current_token and current_token != recorded_token:
                        pid_dead = True
        if expired or pid_dead:
            entry["state"] = "offline"
            entry["offline_at"] = now
            entry["offline_reason"] = "pid_dead" if pid_dead else "heartbeat_timeout"
            newly_offline.append(host_id)
    return newly_offline


def active_hosts_list(hosts: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        dict(entry, host_id=host_id)
        for host_id, entry in sorted(hosts.items())
        if str(entry.get("state") or "") == "active"
    ]


def live_hosts_view(
    state_root: Path | None,
    claims: Mapping[str, Any] | None = None,
    *,
    settlement: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """DOC-20261130-H：把注册表与在途 claims 聚合成"谁在挖什么"的只读视图。

    - 宿主条目给出活性（心跳龄）与容量/域；
    - in-flight 从 supervisor ``active_claims`` 按 ``owner_host_id`` 聚合
      （真源在账本，registry 只补活性和容量）；
    - 离线超保留期的条目只在视图里过滤（报告 pruned_stale），不写盘；
      实际清除由下一次 register/heartbeat 的 prune 或 ``--prune`` 完成；
    - 仍处于 active 但心跳已停滞超过 HOST_PRUNE_AFTER_SECONDS 的条目标记
      ``stale=True``（DOC-20261130-E）：物理状态不变、绝不误杀真实在挖
      宿主，仅让"谁在挖"视图能区分活宿主与心跳停滞条目。
    """
    ts = time.time() if now is None else float(now)
    hosts = load_hosts_unlocked(state_root) if state_root is not None else {}
    claim_iter = (
        list(claims.values()) if isinstance(claims, Mapping) else list(claims or ())
    )
    by_host: dict[str, list[dict[str, Any]]] = {}
    for claim in claim_iter:
        owner = str(getattr(claim, "owner_host_id", "") or "unknown")
        expires = getattr(claim, "lease_expires_at", None)
        try:
            remaining = round(max(0.0, float(expires) - ts), 1)
        except (TypeError, ValueError):
            remaining = None
        by_host.setdefault(owner, []).append({
            "worker_id": str(getattr(claim, "worker_id", "")),
            "unit_ids": list(getattr(claim, "unit_ids", ()) or ()),
            "execution_state": str(getattr(claim, "execution_state", "")),
            "lease_remaining_seconds": remaining,
        })

    hosts_view: list[dict[str, Any]] = []
    pruned_stale = 0
    for host_id, entry in sorted(hosts.items()):
        state = str(entry.get("state") or "offline")
        try:
            hb_age = round(max(0.0, ts - float(entry.get("last_heartbeat_at"))), 1)
        except (TypeError, ValueError):
            hb_age = None
        stale_offline = (
            state != "active"
            and (hb_age is None or hb_age > HOST_PRUNE_AFTER_SECONDS)
        )
        if stale_offline:
            pruned_stale += 1
            continue
        stale_active = bool(
            state == "active"
            and hb_age is not None
            and hb_age > HOST_PRUNE_AFTER_SECONDS
        )
        hosts_view.append({
            "host_id": host_id,
            "state": state,
            "host_kind": entry.get("host_kind"),
            "heartbeat_age_seconds": hb_age,
            "max_concurrency": entry.get("max_concurrency"),
            "active_domain": entry.get("active_domain"),
            "stale": stale_active,
            "inflight_claims": by_host.get(host_id, []),
        })
    unregistered = {
        host_id: claims_list
        for host_id, claims_list in by_host.items()
        if host_id not in hosts
    }
    return {
        "schema_version": 1,
        "observed_at": ts,
        "hosts": hosts_view,
        "claims_without_registry": unregistered,
        "pruned_stale": pruned_stale,
        # DOC-20261130-M（P3）：结算意图广播——栅栏相位对全部宿主可见。
        "settlement": dict(settlement) if isinstance(settlement, Mapping) else None,
        "totals": {
            "hosts": len(hosts_view),
            "active_claims": sum(len(value) for value in by_host.values()),
            "stale_active": sum(1 for item in hosts_view if item.get("stale")),
        },
    }


def register_or_heartbeat_host(
    state_root: Path,
    *,
    host_id: str,
    pid: int | None = None,
    start_token: str | None = None,
    protocol_version: int = SUPERVISOR_PROTOCOL_VERSION,
    ttl_seconds: float = DEFAULT_HOST_TTL_SECONDS,
    max_concurrency: int | None = None,
    host_kind: str = "mcp-host",
    entrypoint: str | None = None,
    inflight_count: int | None = None,
    active_domain: str | None = None,
    active_module: str | None = None,
    now: float | None = None,
    use_lock: bool = True,
    lock_timeout: float = 10.0,
) -> dict[str, Any]:
    """Register or renew a host entry under supervisor.json.lock."""
    if not isinstance(host_id, str) or not host_id.strip():
        raise ValueError("host_id 必须是非空字符串")

    def _op() -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        hosts = load_hosts_unlocked(state_root)
        newly_offline = scavenge_hosts_unlocked(hosts, ts)
        # DOC-20261130-H：每次写入顺带裁剪僵尸条目，registry 不再只增不删。
        pruned = prune_hosts_unlocked(hosts, ts, keep=host_id)

        for other_id, other in hosts.items():
            if other_id == host_id:
                continue
            if str(other.get("state") or "") != "active":
                continue
            other_proto = other.get("protocol_version")
            if isinstance(other_proto, int) and other_proto != protocol_version:
                raise HostProtocolMismatch(
                    f"[HOST_PROTOCOL_MISMATCH] 在线宿主 {other_id} 使用协议版本 "
                    f"{other_proto}，当前宿主 {host_id} 使用协议版本 {protocol_version}；"
                    "请升级对应宿主的 bugx 引擎后再并发加入"
                )

        existing = hosts.get(host_id, {})
        resolved_pid = os.getpid() if pid is None else int(pid)
        # DOC-20261130-P：合并语义——claim 路径注册 pid=0（无宿主进程身份），
        # 不得覆盖既有真实 PID/启动令牌；TTL 取两者最大值，避免后写的短 TTL
        # 把长租约宿主提前判死（反之亦然）。
        existing_pid = existing.get("pid")
        if resolved_pid <= 0 and isinstance(existing_pid, int) and not isinstance(existing_pid, bool) and existing_pid > 0:
            resolved_pid = existing_pid
            resolved_token = start_token if start_token is not None else existing.get("process_start_token")
        else:
            resolved_token = start_token if start_token is not None else process_start_token(resolved_pid)
        try:
            merged_ttl = max(
                float(max(5.0, ttl_seconds)),
                float(existing.get("lease_ttl_seconds") or 0.0),
            )
        except (TypeError, ValueError):
            merged_ttl = float(max(5.0, ttl_seconds))
        joined_at = existing.get("joined_at")
        if not isinstance(joined_at, (int, float)) or str(existing.get("state") or "") == "offline":
            joined_at = ts
        entry: dict[str, Any] = {
            "host_id": host_id,
            "pid": resolved_pid,
            "process_start_token": resolved_token,
            "protocol_version": int(protocol_version),
            "host_kind": str(host_kind or "mcp-host"),
            "entrypoint": entrypoint,
            "state": "active",
            "joined_at": float(joined_at),
            "last_heartbeat_at": ts,
            "lease_ttl_seconds": merged_ttl,
            # DOC-20261130-P：max_concurrency 缺省=None 表示"未声明"——
            # claim/心跳注册不覆盖 pull 已声明的容量（显式值才写入）。
            "max_concurrency": (
                int(max(1, max_concurrency))
                if max_concurrency is not None
                else int(existing.get("max_concurrency") or 4)
            ),
            "inflight_count": (
                int(max(0, inflight_count))
                if inflight_count is not None
                else int(existing.get("inflight_count", 0) or 0)
            ),
            "active_domain": (
                active_domain
                if active_domain is not None
                else existing.get("active_domain")
            ),
            "active_module": (
                active_module
                if active_module is not None
                else existing.get("active_module")
            ),
        }
        hosts[host_id] = entry
        save_hosts_unlocked(state_root, hosts)
        actives = active_hosts_list(hosts)
        return {
            "host": entry,
            "active_hosts": actives,
            "active_host_count": len(actives),
            "newly_offline": newly_offline,
            "pruned_hosts": pruned,
        }

    if use_lock:
        with _supervisor_state_lock(state_root, timeout=lock_timeout):
            return _op()
    return _op()


def detach_host(
    state_root: Path,
    *,
    host_id: str,
    reason: str = "detached",
    now: float | None = None,
    use_lock: bool = True,
    lock_timeout: float = 10.0,
) -> dict[str, Any]:
    """Mark a host offline cleanly."""
    def _op() -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        hosts = load_hosts_unlocked(state_root)
        newly_offline = scavenge_hosts_unlocked(hosts, ts)
        entry = hosts.get(host_id)
        if entry is not None:
            entry["state"] = "offline"
            entry["offline_at"] = ts
            entry["offline_reason"] = reason
            entry["inflight_count"] = 0
            hosts[host_id] = entry
            save_hosts_unlocked(state_root, hosts)
        elif newly_offline:
            save_hosts_unlocked(state_root, hosts)
        actives = active_hosts_list(hosts)
        return {
            "host_id": host_id,
            "detached": entry is not None,
            "active_hosts": actives,
            "active_host_count": len(actives),
            "newly_offline": newly_offline,
        }

    if use_lock:
        with _supervisor_state_lock(state_root, timeout=lock_timeout):
            return _op()
    return _op()


def unit_module_path(unit_id: object) -> str:
    """DOC-20261130-A：从 unit key 提取在挖模块路径。

    unit key 形如 ``内部:<编号>:<path>::<symbol>``；先剥 ``::`` 符号段，再剥
    ``<阶段>:<编号>:`` 前缀。业务链路等不含真实路径的单元返回空串——注册侧据此
    传 None，由 ``register_or_heartbeat_host`` 保留既有值，绝不写入了误导性模块名。
    """
    head = str(unit_id or "").split("::", 1)[0].strip().strip("`")
    parts = head.split(":", 2)
    candidate = parts[2] if len(parts) == 3 else head
    if "/" in candidate or candidate.endswith(".py"):
        return candidate
    return ""


def compute_pull_quota(
    *,
    remaining_units: int,
    active_host_count: int,
    host_inflight: int,
    host_max_concurrency: int,
    max_multi_host_burst: int = MAX_MULTI_HOST_PULL_BURST,
) -> int:
    """Compute how many units a host may atomically pull right now."""
    if remaining_units <= 0:
        return 0
    avail = max(0, int(host_max_concurrency) - max(0, int(host_inflight)))
    if avail <= 0:
        return 0
    n = max(1, int(active_host_count))
    if n == 1:
        return min(avail, remaining_units)
    fair = max(1, math.ceil(remaining_units / n))
    return min(avail, fair, max(1, int(max_multi_host_burst)), remaining_units)
