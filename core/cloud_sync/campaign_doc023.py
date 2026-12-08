#!/usr/bin/env python3
"""DOC-023 多端并发与跨天接力增强客户端协同模块。

职责划分（严格遵循锁解耦与单向锁序）：
1. Finding 仲裁泳道（`finding-outbox.json`）与去重引用凭证（`dedup_reference`）；
2. Living Attack Graph 事件联邦泳道（`attack-graph-outbox.json`，2s/50 条/256 KiB 攒批，
   队列硬上限 2000 条，仅在 `rpc_server`/`worker_orchestrator` 节流，进程退出强制同步 flush）；
3. 跨 Commit 增量覆盖继承（<= 3s `git diff-tree` + 两级保守失效 + `campaign-inherited-coverage.json`）；
4. 脱敏项目画像骨架缓存（gzip <= 256 KiB + SHA-256 与版本强校验）；
5. 共享靶场角色槽位租约、30s 批量 RPS 本地令牌桶与 Fuzz 签名去重（回环地址旁路）；
6. SSE + 幂等 HTTP 轮询兜底控制面与跨端审批（`autonomous_mode` 严禁挂起等人工）。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import ipaddress
import json
import os
import random
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from core.cloud_sync.cloud_client import CloudClient, get_device_id
from core.cloud_sync.consent import (
    campaign_attack_graph_sync_enabled,
    campaign_skeleton_cache_enabled,
)
from core.cloud_sync.sensitive_filter import redact_diagnostics_payload
from core.secure_atomic import (
    AtomicWriteError,
    atomic_write_json,
    file_lock,
    reject_symlink_components,
    sidecar_lock_path,
)

FINDING_OUTBOX_FILENAME = "finding-outbox.json"
ATTACK_GRAPH_OUTBOX_FILENAME = "attack-graph-outbox.json"
ATTACK_GRAPH_CURSOR_FILENAME = "attack-graph-sync-cursor.json"
INHERITED_COVERAGE_FILENAME = "campaign-inherited-coverage.json"
FINDING_ARBITRATION_CACHE_FILENAME = "finding-arbitration-cache.json"

MAX_GRAPH_OUTBOX_ITEMS = 2000
MAX_GRAPH_BATCH_ITEMS = 50
MAX_GRAPH_BATCH_BYTES = 240 * 1024
MAX_SKELETON_GZIP_BYTES = 240 * 1024
ANALYZER_SCHEMA_VERSION = "doc023-v1"

GLOBAL_INVALIDATION_PATTERNS = (
    "go.mod",
    "go.sum",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "requirements",
    "pyproject.toml",
    "poetry.lock",
    "cargo.toml",
    "cargo.lock",
    "pom.xml",
    "build.gradle",
    "auth",
    "middleware",
    "router",
    "routes",
    "security",
    "config",
    ".env",
)


def build_participant_id(
    device_id: str,
    lifecycle_id: str | None = None,
    *,
    worktree_root: str | Path | None = None,
) -> str:
    dev = str(device_id or "").strip()
    life = str(lifecycle_id or "").strip() or "default"
    if worktree_root is not None and str(worktree_root).strip():
        wt_hash = hashlib.sha256(str(Path(worktree_root).resolve()).encode("utf-8")).hexdigest()[:8]
        return f"{dev}:{wt_hash}:{life}"
    return f"{dev}:{life}"


def _sidecar_path(state_path: Path, filename: str) -> Path:
    return Path(state_path).with_name(filename)


def _read_items_locked(path: Path) -> list[dict[str, Any]]:
    reject_symlink_components(path)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("items"), list):
            return [x for x in raw["items"] if isinstance(x, dict)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _write_items_locked(path: Path, items: list[dict[str, Any]]) -> None:
    reject_symlink_components(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, {"schema_version": 1, "items": items}, mode=0o600, indent=2)


def _safe_load_json_dict(path: Path) -> dict[str, Any] | None:
    reject_symlink_components(path)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _load_binding_strict(state_path: Path) -> dict[str, Any] | None:
    from core.cloud_sync.campaign_client import read_campaign_binding

    return read_campaign_binding(state_path)


def _strip_repo_prefix(value: Any, *, prefixes: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _strip_repo_prefix(v, prefixes=prefixes) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_repo_prefix(v, prefixes=prefixes) for v in value]
    if isinstance(value, str):
        out = value
        for pfx in prefixes:
            if pfx and pfx in out:
                out = out.replace(pfx, "")
        return out
    return value


def _sanitize_mapping(value: Any, *, repo_root: Path | None = None) -> Any:
    """递归脱敏字典/列表中的秘钥、敏感键与本机绝对路径（复用 redact_diagnostics_payload）。"""
    prefixes: list[str] = []
    if repo_root is not None:
        raw_p = str(repo_root).rstrip("/") + "/"
        res_p = str(repo_root.resolve()).rstrip("/") + "/"
        for pfx in (res_p, raw_p):
            if pfx not in prefixes:
                prefixes.append(pfx)
    stripped = _strip_repo_prefix(value, prefixes=tuple(prefixes)) if prefixes else value
    cleaned, _ = redact_diagnostics_payload(stripped, mask_source=False)
    return cleaned


def _flush_lane_outbox(
    outbox_path: Path,
    *,
    client: CloudClient,
    batch_limit: int,
    send_fn: Callable[[str, str, str, list[dict[str, Any]]], Any],
) -> dict[str, Any]:
    """三泳道通用锁外 FIFO 排干原语：持锁读快照 → 锁外 HTTP → 持锁按 key 移除。"""
    reject_symlink_components(outbox_path)
    with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
        snapshot = _read_items_locked(outbox_path)
    if not snapshot:
        return {"status": "empty", "sent": 0, "pending": 0}

    sent = 0
    idx = 0
    stopped_error = ""
    while idx < len(snapshot):
        cid = str(snapshot[idx].get("campaign_id") or "")
        dev_id = str(snapshot[idx].get("device_id") or get_device_id())
        part_id = str(snapshot[idx].get("participant_id") or build_participant_id(dev_id))
        batch: list[dict[str, Any]] = []
        batch_bytes = 0
        while idx < len(snapshot) and len(batch) < batch_limit:
            item = snapshot[idx]
            if (
                str(item.get("campaign_id") or "") != cid
                or str(item.get("device_id") or dev_id) != dev_id
                or str(item.get("participant_id") or part_id) != part_id
            ):
                break
            item_size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
            if batch and batch_bytes + item_size > MAX_GRAPH_BATCH_BYTES:
                break
            batch.append(item)
            batch_bytes += item_size
            idx += 1

        res = send_fn(cid, dev_id, part_id, batch)
        if res.ok:
            done_keys = {str(it.get("idempotency_key") or it.get("event_id") or "") for it in batch}
            with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
                cur = _read_items_locked(outbox_path)
                rem = [
                    it for it in cur
                    if str(it.get("idempotency_key") or it.get("event_id") or "") not in done_keys
                ]
                _write_items_locked(outbox_path, rem)
            sent += len(batch)
            continue

        code = res.status or 0
        # 永久性 4xx（非 401/408/425/429）丢弃有毒批头避免无限阻塞 FIFO
        if 400 <= code < 500 and code not in {401, 408, 425, 429}:
            drop_keys = {str(it.get("idempotency_key") or it.get("event_id") or "") for it in batch}
            with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
                cur = _read_items_locked(outbox_path)
                rem = [
                    it for it in cur
                    if str(it.get("idempotency_key") or it.get("event_id") or "") not in drop_keys
                ]
                _write_items_locked(outbox_path, rem)
            stopped_error = res.error or f"http_{code}"
            continue
        stopped_error = res.error or f"http_{code or 'network_error'}"
        break

    with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
        pending = len(_read_items_locked(outbox_path))
    return {
        "status": "degraded_pending" if pending > 0 else "flushed",
        "sent": sent,
        "pending": pending,
        "error": stopped_error,
    }


# ---------------------------------------------------------------------------
# 设计项 1：Finding 仲裁泳道、去重查询与 dedup_reference 凭证
# ---------------------------------------------------------------------------

def enqueue_finding_arbitration_event(
    state_path: Path,
    *,
    root_cause_fingerprint: str,
    action: str,
    verify_fence_token: int = 0,
    sink_type: str = "",
    unit_id: str = "",
    summary: str = "",
    source_relative_path: str = "",
    repo_root: Path | None = None,
) -> bool:
    binding = _load_binding_strict(state_path)
    if not binding:
        return False
    cid = str(binding["campaign_id"])
    dev_id = str(binding["device_id"])
    part_id = str(binding["participant_id"])
    fp = str(root_cause_fingerprint or "").strip()
    act = str(action or "").strip()
    if not fp or act not in {"confirm", "reject", "retract"}:
        return False

    clean_summary = str(_sanitize_mapping(summary, repo_root=repo_root))
    clean_rel = str(_sanitize_mapping(source_relative_path, repo_root=repo_root))
    seed = json.dumps(
        {
            "campaign_id": cid,
            "participant_id": part_id,
            "fp": fp,
            "action": act,
            "fence": int(verify_fence_token or 0),
            "unit_id": unit_id,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    idem = "fidem_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    entry = {
        "campaign_id": cid,
        "device_id": dev_id,
        "participant_id": part_id,
        "idempotency_key": idem,
        "root_cause_fingerprint": fp,
        "action": act,
        "verify_fence_token": int(verify_fence_token or 0),
        "sink_type": str(sink_type or "").strip(),
        "unit_id": str(unit_id or "").strip(),
        "summary": clean_summary,
        "source_relative_path": clean_rel,
        "enqueued_at": round(time.time(), 3),
    }
    outbox = _sidecar_path(state_path, FINDING_OUTBOX_FILENAME)
    reject_symlink_components(outbox)
    with file_lock(sidecar_lock_path(outbox), shared=False, mode="wait", timeout=15.0):
        cur = _read_items_locked(outbox)
        if any(str(it.get("idempotency_key") or "") == idem for it in cur):
            return False
        cur.append(entry)
        _write_items_locked(outbox, cur)
    return True


def flush_finding_outbox(state_path: Path, *, client: CloudClient | None = None) -> dict[str, Any]:
    cli = client or CloudClient()
    outbox = _sidecar_path(state_path, FINDING_OUTBOX_FILENAME)
    return _flush_lane_outbox(
        outbox,
        client=cli,
        batch_limit=50,
        send_fn=lambda cid, dev, part, batch: cli.submit_finding_events(
            cid,
            {
                "device_id": dev,
                "participant_id": part,
                "events": [
                    {
                        "idempotency_key": it["idempotency_key"],
                        "root_cause_fingerprint": it["root_cause_fingerprint"],
                        "action": it["action"],
                        "verify_fence_token": int(it.get("verify_fence_token") or 0),
                        "sink_type": it.get("sink_type") or "",
                        "unit_id": it.get("unit_id") or "",
                        "summary": it.get("summary") or "",
                        "source_relative_path": it.get("source_relative_path") or "",
                    }
                    for it in batch
                ],
            },
        ),
    )


def refresh_finding_arbitration_cache(
    state_path: Path,
    *,
    client: CloudClient | None = None,
) -> dict[str, dict[str, Any]]:
    binding = _load_binding_strict(state_path)
    if not binding:
        return {}
    cli = client or CloudClient()
    res = cli.list_findings_arbitration(str(binding["campaign_id"]))
    cache_path = _sidecar_path(state_path, FINDING_ARBITRATION_CACHE_FILENAME)
    if not res.ok:
        cached = _safe_load_json_dict(cache_path)
        items = (cached or {}).get("by_fp")
        return dict(items) if isinstance(items, dict) else {}
    data = res.data.get("data") if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict) else (res.data or {})
    by_fp: dict[str, dict[str, Any]] = {}
    for row in (data.get("items") or []):
        if isinstance(row, Mapping):
            fp = str(row.get("root_cause_fingerprint") or "").strip()
            if fp:
                by_fp[fp] = dict(row)
    try:
        reject_symlink_components(cache_path)
        atomic_write_json(cache_path, {"schema_version": 1, "by_fp": by_fp, "updated_at": round(time.time(), 3)}, mode=0o600)
    except (AtomicWriteError, OSError):
        pass
    return by_fp


def load_cached_skip_fingerprints(state_path: Path) -> set[str]:
    """读取本地仲裁缓存：跳过已被其他设备 confirmed 或在途 verifying 的指纹。"""
    binding = _load_binding_strict(state_path)
    if not binding:
        return set()
    self_part = str(binding["participant_id"])
    cache = _safe_load_json_dict(_sidecar_path(state_path, FINDING_ARBITRATION_CACHE_FILENAME)) or {}
    by_fp = cache.get("by_fp")
    if not isinstance(by_fp, Mapping):
        return set()
    skip: set[str] = set()
    for fp, info in by_fp.items():
        if not isinstance(info, Mapping):
            continue
        st = str(info.get("status") or "")
        owner = str(info.get("owner_participant_id") or "")
        if st == "confirmed":
            skip.add(str(fp))
        elif st == "verifying" and owner and owner != self_part:
            skip.add(str(fp))
    return skip


def build_dedup_reference_evidence(
    unit_id: str,
    *,
    remote_finding_fp: str,
    source_device_id: str,
    target_fingerprint: str = "",
) -> dict[str, Any]:
    """为命中远程去重而跳过 PoC 复现的单元构造非计分覆盖凭证（DOC-023 §2.2 #4）。"""
    return {
        "unit_id": str(unit_id),
        "status": "passed",
        "exit_code": 0,
        "evidence_type": "dedup_reference",
        "dedup_remote_finding_fp": str(remote_finding_fp),
        "source_device_id": str(source_device_id),
        "target_fingerprint": str(target_fingerprint or ""),
        "credited": False,
    }


def release_remote_finding_leases(state_path: Path, *, client: CloudClient | None = None) -> int:
    binding = _load_binding_strict(state_path)
    if not binding:
        return 0
    cli = client or CloudClient()
    res = cli.release_finding_leases(
        str(binding["campaign_id"]),
        {"device_id": binding["device_id"], "participant_id": binding["participant_id"]},
    )
    if not res.ok:
        return 0
    data = res.data.get("data") if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict) else (res.data or {})
    return int(data.get("released_count") or 0)


# ---------------------------------------------------------------------------
# 设计项 2：Attack Graph 云端增量事件联邦（无回声 + 有界队列）
# ---------------------------------------------------------------------------

def enqueue_attack_graph_events(
    state_path: Path,
    events: Sequence[Mapping[str, Any]],
    *,
    repo_root: Path | None = None,
) -> int:
    if not campaign_attack_graph_sync_enabled():
        return 0
    binding = _load_binding_strict(state_path)
    if not binding or not events:
        return 0
    cid = str(binding["campaign_id"])
    dev_id = str(binding["device_id"])
    part_id = str(binding["participant_id"])

    outbox = _sidecar_path(state_path, ATTACK_GRAPH_OUTBOX_FILENAME)
    reject_symlink_components(outbox)
    prepared: list[dict[str, Any]] = []
    for idx, ev in enumerate(events, start=1):
        # 严禁将远端拉回来的事件再次入队（杜绝 Echo Loop）
        if str(ev.get("source") or "") == "remote":
            continue
        etype = str(ev.get("event_type") or "").strip()
        if not etype:
            continue
        payload = _sanitize_mapping(ev.get("payload") or ev, repo_root=repo_root)
        local_seq = int(ev.get("seq") or idx)
        seed = json.dumps(
            {"cid": cid, "part": part_id, "seq": local_seq, "type": etype, "payload": payload},
            sort_keys=True,
            ensure_ascii=False,
        )
        eid = "ag_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
        prepared.append({
            "campaign_id": cid,
            "device_id": dev_id,
            "participant_id": part_id,
            "event_id": eid,
            "local_seq": local_seq,
            "event_type": etype,
            "payload": payload,
            "enqueued_at": round(time.time(), 3),
        })
    if not prepared:
        return 0

    with file_lock(sidecar_lock_path(outbox), shared=False, mode="wait", timeout=15.0):
        cur = _read_items_locked(outbox)
        seen = {str(it.get("event_id") or "") for it in cur}
        added = 0
        for item in prepared:
            if item["event_id"] in seen:
                continue
            cur.append(item)
            seen.add(item["event_id"])
            added += 1
        if len(cur) > MAX_GRAPH_OUTBOX_ITEMS:
            # 队列超限时优先保留 hypothesis_verified / hypothesis_rejected 终态事件，裁剪最早非终态事件
            terminal = [it for it in cur if it.get("event_type") in {"hypothesis_verified", "hypothesis_rejected"}]
            non_term = [it for it in cur if it.get("event_type") not in {"hypothesis_verified", "hypothesis_rejected"}]
            keep_non_term = max(0, MAX_GRAPH_OUTBOX_ITEMS - len(terminal))
            cur = (non_term[-keep_non_term:] if keep_non_term > 0 else []) + terminal[-MAX_GRAPH_OUTBOX_ITEMS:]
        if added:
            _write_items_locked(outbox, cur)
        return added


def flush_attack_graph_outbox(state_path: Path, *, client: CloudClient | None = None) -> dict[str, Any]:
    if not campaign_attack_graph_sync_enabled():
        return {"status": "disabled_by_consent", "sent": 0, "pending": 0}
    cli = client or CloudClient()
    outbox = _sidecar_path(state_path, ATTACK_GRAPH_OUTBOX_FILENAME)
    return _flush_lane_outbox(
        outbox,
        client=cli,
        batch_limit=MAX_GRAPH_BATCH_ITEMS,
        send_fn=lambda cid, dev, part, batch: cli.push_attack_graph_events(
            cid,
            {
                "device_id": dev,
                "participant_id": part,
                "events": [
                    {
                        "event_id": it["event_id"],
                        "local_seq": int(it.get("local_seq") or 0),
                        "event_type": it["event_type"],
                        "payload": it.get("payload") or {},
                    }
                    for it in batch
                ],
            },
            compress=True,
        ),
    )


def pull_and_merge_attack_graph(
    root: Path,
    state_path: Path,
    *,
    client: CloudClient | None = None,
) -> dict[str, Any]:
    if not campaign_attack_graph_sync_enabled():
        return {"status": "disabled_by_consent", "merged": 0}
    binding = _load_binding_strict(state_path)
    if not binding:
        return {"status": "no_binding", "merged": 0}
    cid = str(binding["campaign_id"])
    part_id = str(binding["participant_id"])
    cursor_path = _sidecar_path(state_path, ATTACK_GRAPH_CURSOR_FILENAME)
    cur_state = _safe_load_json_dict(cursor_path) or {}
    cursor = int(cur_state.get("cursor") or 0) if cur_state.get("campaign_id") == cid else 0
    etag = str(cur_state.get("etag") or "") if cur_state.get("campaign_id") == cid else ""

    cli = client or CloudClient()
    res = cli.pull_attack_graph_events(
        cid,
        cursor=cursor,
        exclude_participant=part_id,
        limit=200,
        etag=etag,
    )
    if res.status == 304:
        return {"status": "not_modified", "merged": 0, "cursor": cursor}
    if not res.ok:
        return {"status": "degraded", "merged": 0, "cursor": cursor, "error": res.error}

    data = res.data.get("data") if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict) else (res.data or {})
    events = [e for e in (data.get("events") or []) if isinstance(e, Mapping) and str(e.get("origin_participant_id") or "") != part_id]
    merged = 0
    if events:
        from core.autonomous_cve import attack_graph_store
        merged = attack_graph_store.absorb_remote_events(root, events)
    next_cursor = int(data.get("next_cursor") or cursor)
    if next_cursor >= cursor:
        try:
            reject_symlink_components(cursor_path)
            atomic_write_json(
                cursor_path,
                {
                    "campaign_id": cid,
                    "cursor": next_cursor,
                    "etag": f'W/"ag-{next_cursor}"',
                    "updated_at": round(time.time(), 3),
                },
                mode=0o600,
            )
        except (AtomicWriteError, OSError):
            pass
    return {"status": "merged", "merged": merged, "cursor": next_cursor}


# ---------------------------------------------------------------------------
# 设计项 3：跨 Commit 增量覆盖继承 + 两级保守失效
# ---------------------------------------------------------------------------

def _git_nearest_ancestor_commit(root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD~1^{tree}"],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def compute_safe_tree_diff_inheritance(
    root: Path,
    prev_tree_oid: str | None,
    curr_tree_oid: str | None,
    unit_ids: Sequence[str],
) -> tuple[list[str], list[str], str]:
    """两级保守判定跨 commit 可继承单元（超时<=3s/浅克隆/全局配置变更一律 fail-closed）。"""
    all_units = sorted({str(u).strip() for u in unit_ids if str(u).strip()})
    if not prev_tree_oid or not curr_tree_oid or prev_tree_oid == curr_tree_oid or not all_units:
        return [], all_units, "missing_or_identical_tree"
    from core.supervisor_types.target_fingerprint import disjoint_scoped_units, git_diff_paths

    t0 = time.monotonic()
    changed = git_diff_paths(root, prev_tree_oid, curr_tree_oid)
    if changed is None or (time.monotonic() - t0) > 3.0:
        return [], all_units, "diff_unavailable_or_timeout"

    for path in changed:
        lower = path.lower()
        if any(pat in lower for pat in GLOBAL_INVALIDATION_PATTERNS):
            return [], all_units, f"global_dependency_changed:{path}"

    unchanged: list[str] = []
    invalidated: list[str] = []
    for uid in all_units:
        if disjoint_scoped_units(root, [uid], changed):
            unchanged.append(uid)
        else:
            invalidated.append(uid)

    if len(invalidated) / max(1, len(all_units)) > 0.40:
        return [], all_units, "too_many_units_changed"
    return unchanged, invalidated, "ok"


def save_inherited_coverage_proofs(
    state_path: Path,
    *,
    target_fingerprint: str,
    inherited_units: Sequence[Mapping[str, Any]],
) -> Path:
    path = _sidecar_path(state_path, INHERITED_COVERAGE_FILENAME)
    reject_symlink_components(path)
    by_unit: dict[str, dict[str, Any]] = {}
    for row in inherited_units:
        uid = str(row.get("unit_id") or "").strip()
        if not uid:
            continue
        by_unit[uid] = {
            "unit_id": uid,
            "inherited_from_campaign_id": str(row.get("inherited_from_campaign_id") or ""),
            "coverage_proof_digest": str(row.get("coverage_proof_digest") or ""),
            "unit_revision": int(row.get("unit_revision") or 1),
            "target_fingerprint": str(target_fingerprint or ""),
        }
    with file_lock(sidecar_lock_path(path), shared=False, mode="wait", timeout=10.0):
        atomic_write_json(path, {"schema_version": 1, "units": by_unit}, mode=0o600, indent=2)
    return path


def load_inherited_coverage_proofs(state_path: Path, *, expected_target_fingerprint: str = "") -> dict[str, dict[str, Any]]:
    path = _sidecar_path(state_path, INHERITED_COVERAGE_FILENAME)
    data = _safe_load_json_dict(path)
    if not data or not isinstance(data.get("units"), Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for uid, meta in data["units"].items():
        if not isinstance(meta, Mapping):
            continue
        if expected_target_fingerprint and str(meta.get("target_fingerprint") or "") != expected_target_fingerprint:
            continue
        if meta.get("inherited_from_campaign_id") and meta.get("coverage_proof_digest"):
            out[str(uid)] = dict(meta)
    return out


def purge_inherited_coverage_units(state_path: Path, unit_ids: Iterable[str]) -> list[str]:
    """purge-first：本地先清除继承凭证再向云端发送 invalidate，防止复活死锁。"""
    wanted = {str(u).strip() for u in unit_ids if str(u).strip()}
    if not wanted:
        return []
    path = _sidecar_path(state_path, INHERITED_COVERAGE_FILENAME)
    if not path.is_file():
        return []
    removed: list[str] = []
    with file_lock(sidecar_lock_path(path), shared=False, mode="wait", timeout=10.0):
        data = _safe_load_json_dict(path) or {}
        units = dict(data.get("units") or {})
        for uid in wanted:
            if units.pop(uid, None) is not None:
                removed.append(uid)
        if removed:
            atomic_write_json(path, {"schema_version": 1, "units": units}, mode=0o600, indent=2)
    return sorted(removed)


# ---------------------------------------------------------------------------
# 设计项 4：脱敏静态骨架缓存
# ---------------------------------------------------------------------------

def pack_skeleton_payload(skeleton: Mapping[str, Any], *, repo_root: Path | None = None) -> tuple[str, str]:
    sanitized = _sanitize_mapping(dict(skeleton), repo_root=repo_root)
    raw = json.dumps(sanitized, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    gz = gzip.compress(raw, compresslevel=6)
    if len(gz) > MAX_SKELETON_GZIP_BYTES:
        raise ValueError(f"骨架缓存超出上限: {len(gz)} > {MAX_SKELETON_GZIP_BYTES}")
    return digest, base64.b64encode(gz).decode("ascii")


def unpack_and_verify_skeleton(
    payload_sha256: str,
    skeleton_gzip_b64: str,
    *,
    expected_manifest_digest: str = "",
) -> dict[str, Any] | None:
    try:
        gz = base64.b64decode(skeleton_gzip_b64.encode("ascii"))
        raw = gzip.decompress(gz)
    except (ValueError, OSError):
        return None
    if hashlib.sha256(raw).hexdigest() != str(payload_sha256 or "").strip():
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    if expected_manifest_digest and str(obj.get("manifest_digest") or "") != expected_manifest_digest:
        return None
    return obj


# ---------------------------------------------------------------------------
# 设计项 5：共享靶场槽位租约 + 30s 批量 RPS 令牌桶 + Fuzz 去重
# ---------------------------------------------------------------------------

def is_shared_remote_target(url: str, *, explicit_env_id: str | None = None) -> bool:
    """回环地址未显式声明共享环境 ID 时一律旁路云端靶场协调。"""
    if explicit_env_id and str(explicit_env_id).strip():
        return True
    parsed = urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").strip().lower()
    if not host or host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}:
        return False
    try:
        if ipaddress.ip_address(host).is_loopback:
            return False
    except ValueError:
        pass
    return True


def compute_fuzz_sig_hash(
    *,
    method: str,
    route_template: str,
    param_names: Iterable[str],
    probe_family: str,
    vector_id: str,
) -> str:
    canonical = json.dumps(
        {
            "method": str(method or "").upper(),
            "route": str(route_template or ""),
            "params": sorted({str(p) for p in param_names if str(p)}),
            "family": str(probe_family or ""),
            "vector": str(vector_id or ""),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LocalBatchRateLimiter:
    """由云端 30s 租约窗口授予的本地令牌桶（零逐请求 HTTP RTT）。"""

    def __init__(self, *, granted_rps: int = 20, window_seconds: int = 30) -> None:
        self.granted_rps = max(1, int(granted_rps))
        self.window_seconds = max(1, int(window_seconds))
        self._tokens = float(self.granted_rps)
        self._last_refill = time.monotonic()
        self._lock = threading.Lock()

    def reconfigure(self, *, granted_rps: int, window_seconds: int) -> None:
        with self._lock:
            self.granted_rps = max(1, int(granted_rps))
            self.window_seconds = max(1, int(window_seconds))

    def acquire(self, count: int = 1) -> float:
        with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last_refill)
            self._tokens = min(float(self.granted_rps), self._tokens + elapsed * self.granted_rps)
            self._last_refill = now
            if self._tokens >= count:
                self._tokens -= count
                return 0.0
            deficit = count - self._tokens
            wait_s = deficit / float(self.granted_rps)
            self._tokens = 0.0
            return round(wait_s, 4)


class TargetEnvCoordinator:
    """黑盒/Fuzz 多端共享远端靶场协调器（零真实凭据上云）。"""

    def __init__(
        self,
        *,
        campaign_id: str,
        device_id: str,
        participant_id: str,
        target_url: str,
        explicit_env_id: str | None = None,
        client: CloudClient | None = None,
    ) -> None:
        self.campaign_id = str(campaign_id)
        self.device_id = str(device_id)
        self.participant_id = str(participant_id)
        self.enabled = is_shared_remote_target(target_url, explicit_env_id=explicit_env_id)
        self.env_fp = str(explicit_env_id or "").strip() or hashlib.sha256(str(target_url).encode("utf-8")).hexdigest()[:24]
        self.client = client or CloudClient()
        self.limiter = LocalBatchRateLimiter()
        self._held_slots: dict[str, str] = {}

    def claim_role_slot(self, role_slot_id: str, *, ttl_seconds: int = 300) -> dict[str, Any]:
        if not self.enabled:
            return {"granted": True, "bypassed": True, "role_slot_id": role_slot_id}
        res = self.client.claim_env_slot_lease(
            self.campaign_id,
            {
                "device_id": self.device_id,
                "participant_id": self.participant_id,
                "target_env_fingerprint": self.env_fp,
                "role_slot_id": role_slot_id,
                "ttl_seconds": ttl_seconds,
            },
        )
        data = res.data.get("data") if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict) else (res.data or {})
        if res.ok and data.get("granted"):
            self._held_slots[role_slot_id] = str(data.get("lease_id") or "")
            self.limiter.reconfigure(
                granted_rps=int(data.get("granted_rps") or 20),
                window_seconds=int(data.get("window_seconds") or 30),
            )
            return dict(data)
        base_retry = int(data.get("retry_after_seconds") or 5)
        jitter = round(random.uniform(0.1, 1.0), 2)
        return {
            "granted": False,
            "reason": "ENV_SLOT_BUSY",
            "role_slot_id": role_slot_id,
            "retry_after_seconds": base_retry + jitter,
            "wait_ticket": str(data.get("wait_ticket") or ""),
        }

    def release_all_slots(self) -> int:
        if not self.enabled or not self._held_slots:
            return 0
        released = 0
        for slot_id, lease_id in list(self._held_slots.items()):
            res = self.client.release_env_slot_lease(
                self.campaign_id,
                {
                    "device_id": self.device_id,
                    "participant_id": self.participant_id,
                    "target_env_fingerprint": self.env_fp,
                    "role_slot_id": slot_id,
                    "lease_id": lease_id,
                },
            )
            if res.ok:
                released += 1
            self._held_slots.pop(slot_id, None)
        return released

    def filter_fuzz_batch(self, sig_hashes: Sequence[str], *, mode: str = "claim") -> tuple[list[str], list[str]]:
        if not self.enabled or not sig_hashes:
            return list(sig_hashes), []
        res = self.client.dedup_fuzz_signatures(
            self.campaign_id,
            {
                "device_id": self.device_id,
                "participant_id": self.participant_id,
                "target_env_fingerprint": self.env_fp,
                "fuzz_sig_hashes": list(sig_hashes),
                "mode": mode,
            },
        )
        if not res.ok:
            return list(sig_hashes), []
        data = res.data.get("data") if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict) else (res.data or {})
        return list(data.get("claimable_hashes") or []), list(data.get("skipped_hashes") or [])


def oast_token_owned_by_participant(token_meta: Mapping[str, Any], participant_id: str) -> bool:
    owner = str(token_meta.get("participant_id") or "").strip()
    return not owner or owner == str(participant_id).strip()


# ---------------------------------------------------------------------------
# 设计项 6：SSE + HTTP 轮询兜底跨端控制与审批（autonomous_mode 严禁阻塞）
# ---------------------------------------------------------------------------

def wait_for_remote_or_local_approval(
    *,
    campaign_id: str,
    device_id: str,
    participant_id: str,
    lifecycle_id: str,
    action_type: str,
    action_digest: str,
    approval_nonce: str,
    autonomous_mode: bool,
    timeout_seconds: int = 1800,
    poll_interval_seconds: float = 2.0,
    client: CloudClient | None = None,
) -> dict[str, Any]:
    """跨端审批接力：autonomous_mode 严禁挂起等待；交互模式 SSE/HTTP 兜底 + 严格 nonce 校验。"""
    if autonomous_mode:
        return {
            "status": "skipped_autonomous_mode",
            "decision": "autonomous_bypass",
            "approval_nonce": approval_nonce,
        }
    cli = client or CloudClient()
    cli.create_pending_approval(
        campaign_id,
        {
            "device_id": device_id,
            "participant_id": participant_id,
            "lifecycle_id": lifecycle_id,
            "approval_nonce": approval_nonce,
            "action_type": action_type,
            "action_digest": action_digest,
            "ttl_seconds": timeout_seconds,
        },
    )
    deadline = time.monotonic() + max(1, int(timeout_seconds))
    while time.monotonic() < deadline:
        res = cli.list_pending_approvals(campaign_id)
        if res.ok:
            data = res.data.get("data") if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict) else (res.data or {})
            for item in (data.get("approvals") or []):
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("approval_nonce") or "") != approval_nonce:
                    continue
                if str(item.get("action_digest") or "") != action_digest:
                    return {"status": "rejected_digest_mismatch", "approval_nonce": approval_nonce}
                st = str(item.get("status") or "")
                if st in {"approved", "rejected", "paused", "aborted"}:
                    return {
                        "status": "decided",
                        "decision": st,
                        "approval_nonce": approval_nonce,
                        "decided_by_device_id": str(item.get("decided_by_device_id") or ""),
                    }
                if st == "expired":
                    return {"status": "blocked_expired", "approval_nonce": approval_nonce}
        time.sleep(min(poll_interval_seconds, max(0.05, deadline - time.monotonic())))
    return {"status": "blocked_timeout", "approval_nonce": approval_nonce}
