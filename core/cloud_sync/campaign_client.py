#!/usr/bin/env python3
"""DOC-021 多设备云端并发/接力挖掘客户端协调层（P1b）。

核心不变量：
1. 默认关闭（opt-in）：未显式开启 `--networked` 或 `cloud.campaign_enabled=true` 时，
   零云端 campaign 调用、零副作用文件、单机默认行为 100% 不变。
2. 锁解耦与防死锁：任何 Supervisor 持锁事务（`_mutate`）内**绝对不**发起网络请求；
   checkpoint / invalidate_coverage 仅在释放 Supervisor 锁后向本地独立 `campaign-outbox.json`
   追加文件队列项（各自使用独立 file_lock，严禁反向套锁）。
3. 出站队列单线程/进程安全：flush 采用“加 outbox 锁读快照 → 锁外 HTTP → 加 outbox 锁按
   idempotency_key 移除已确认或进死信条目”的三段式，确保并发写入绝不丢失且 FIFO 保序。
4. 失败诚实降级：服务端不可达/5xx 时保留 FIFO 队头以便下次 `pre`/`post`/`bugx campaign sync`
   重试；永久性 4xx/403（如非 owner 撤回）移入 `campaign-dead-letter.json` 并留痕。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from core.cloud_sync.cloud_client import (
    CloudClient,
    get_device_id,
    load_cloud_config,
)
from core.cloud_sync.cloud_onboard import (
    CloudOnboardError,
    derive_project_key,
    load_committed_identity,
    load_project_binding_info,
    validate_project_key,
)
from core.infra.client_metadata import current_build_id
from core.secure_atomic import (
    AtomicWriteError,
    atomic_write_json,
    file_lock,
    reject_symlink_components,
    sidecar_lock_path,
)

CAMPAIGN_BINDING_SCHEMA = 2
CAMPAIGN_BINDING_FILENAME = "campaign-binding.json"
CAMPAIGN_OUTBOX_FILENAME = "campaign-outbox.json"
CAMPAIGN_DEAD_LETTER_FILENAME = "campaign-dead-letter.json"
CAMPAIGN_LATEST_REL = Path(".bugx") / "campaign-latest.json"
CAMPAIGN_OVERVIEW_CACHE_REL = Path(".bugx") / "campaign-overview-cache.json"

TERMINAL_OR_RETRY_STATUSES = {
    "covered",
    "not_applicable",
    "unverified",
    "partial",
    "blocked",
}


@dataclass(frozen=True)
class JoinGateResult:
    """加入同一多设备挖掘 Campaign 的 5 项硬准入条件检查结果。"""

    ok: bool
    checks: dict[str, dict[str, Any]]
    errors: list[str]
    project_key: str = ""
    tree_oid: str = ""
    manifest_digest: str = ""
    device_id: str = ""
    engine_build: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": self.checks,
            "errors": list(self.errors),
            "project_key": self.project_key,
            "tree_oid": self.tree_oid,
            "manifest_digest": self.manifest_digest,
            "device_id": self.device_id,
            "engine_build": self.engine_build,
        }


def is_campaign_enabled(
    *,
    cli_networked: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """判定当前运行是否显式启用多设备云端协同模式（默认关闭）。"""
    if cli_networked is False:
        return False
    if cli_networked is True:
        return True
    env_map = env if env is not None else os.environ
    raw_env = str(env_map.get("BUGX_CAMPAIGN_ENABLED") or "").strip().lower()
    if raw_env in {"1", "true", "yes", "on"}:
        return True
    if raw_env in {"0", "false", "no", "off"}:
        return False
    try:
        cfg = load_cloud_config()
    except (OSError, ValueError):
        return False
    return bool(cfg.get("campaign_enabled") is True)


def binding_path_for_state(state_path: Path) -> Path:
    return Path(state_path).with_name(CAMPAIGN_BINDING_FILENAME)


def outbox_path_for_state(state_path: Path) -> Path:
    return Path(state_path).with_name(CAMPAIGN_OUTBOX_FILENAME)


def dead_letter_path_for_state(state_path: Path) -> Path:
    return Path(state_path).with_name(CAMPAIGN_DEAD_LETTER_FILENAME)


def resolve_active_state_path(root: Path) -> Path | None:
    """解析当前项目活动 lifecycle 对应的 supervisor.json 路径（只读不写）。"""
    root = Path(root).resolve()
    try:
        from core import bugx_paths
        scope = bugx_paths.scope(root)
        if scope.supervisor.is_file() or binding_path_for_state(scope.supervisor).is_file():
            return scope.supervisor
    except Exception:
        pass
    latest = root / CAMPAIGN_LATEST_REL
    if latest.is_file() and not latest.is_symlink():
        try:
            data = json.loads(latest.read_text(encoding="utf-8"))
            raw_sp = str((data or {}).get("state_path") or "").strip()
            if raw_sp:
                cand = Path(raw_sp)
                if cand.is_file() or binding_path_for_state(cand).is_file():
                    return cand
        except (OSError, ValueError, TypeError):
            pass
    return None


def compute_manifest_digest(unit_ids: Iterable[str]) -> str:
    """计算规范化覆盖清单的确定性 SHA-256 摘要，用于多设备同目标校验。"""
    normalized = sorted({str(u).strip() for u in unit_ids if str(u).strip()})
    blob = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def rank_candidate_units(
    unit_ids: Sequence[str],
    campaign_id: str,
    device_id: str,
) -> list[str]:
    """基于 (campaign_id, device_id, unit_id) 生成各设备错峰确定性候选序列。"""
    seen: set[str] = set()
    unique: list[str] = []
    for raw in unit_ids:
        uid = str(raw).strip()
        if uid and uid not in seen:
            seen.add(uid)
            unique.append(uid)
    return sorted(
        unique,
        key=lambda uid: hashlib.sha256(f"{campaign_id}:{device_id}:{uid}".encode("utf-8")).hexdigest(),
    )


def _git_output(root: Path, *args: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def compute_repo_tree_state(root: Path) -> dict[str, Any]:
    """读取并校验目标仓库的 clean worktree 状态与 HEAD^{tree} OID。"""
    root = Path(root).resolve()
    rc_head, tree_oid, err_head = _git_output(root, "rev-parse", "--verify", "HEAD^{tree}")
    if rc_head != 0 or not tree_oid:
        return {
            "ok": False,
            "tree_oid": "",
            "dirty_files": [],
            "error": err_head or "仓库缺少有效 Git HEAD commit（需已提交 commit 才可协同）",
        }
    # 排除运行时目录 `.bugx/`，其余源码与配置未提交修改/未跟踪文件必须视为脏工作树。
    rc_st, st_out, err_st = _git_output(
        root, "status", "--porcelain", "--untracked-files=normal", "--", ".", ":(exclude).bugx",
    )
    if rc_st != 0:
        return {
            "ok": False,
            "tree_oid": tree_oid,
            "dirty_files": [],
            "error": err_st or "无法读取 Git 工作区状态",
        }
    dirty = []
    for raw_line in st_out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # bugx init 会在目标仓库本地创建未跟踪的 .agents/ 宿主入口目录；
        # 仅忽略未跟踪的 ?? .agents/，任何已跟踪改动或其余未跟踪文件一律判脏。
        if line.startswith("?? .agents"):
            continue
        dirty.append(line)
    if dirty:
        return {
            "ok": False,
            "tree_oid": tree_oid,
            "dirty_files": dirty[:20],
            "error": f"存在未提交改动（{len(dirty)} 项，如 {dirty[0]}），多设备协同要求工作树干净且指向同一 tree",
        }
    return {
        "ok": True,
        "tree_oid": tree_oid,
        "dirty_files": [],
        "error": "",
    }


def resolve_campaign_project_key(root: Path) -> tuple[str, str]:
    """按 .bugx/cloud-project.json > .bugx-project.json > Git 远端确定性推导解析 project_key。"""
    root = Path(root).resolve()
    try:
        binding = load_project_binding_info(root)
        if binding.get("project_key"):
            return validate_project_key(binding["project_key"]), "cloud-project.json"
    except CloudOnboardError:
        pass
    try:
        committed = load_committed_identity(root)
        if committed.get("project_key"):
            return validate_project_key(committed["project_key"]), ".bugx-project.json"
    except CloudOnboardError:
        pass
    rc_rem, remote, _ = _git_output(root, "config", "--get", "remote.origin.url")
    if rc_rem == 0 and remote:
        try:
            derived = derive_project_key(root)
            return validate_project_key(derived), "git-origin-derived"
        except CloudOnboardError:
            pass
    return "", "missing"


def evaluate_join_gate(
    root: Path,
    client: CloudClient,
    *,
    unit_ids: Sequence[str],
    min_engine_build: int = 0,
) -> JoinGateResult:
    """DOC-021 多设备入局 5 项硬条件门禁（任一不满足即拒绝协同并给出可执行修复提示）。"""
    root = Path(root).resolve()
    checks: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    # 1. 云端登录态校验
    has_cred = bool(
        (client.cred.token or client.cred.api_key)
        and getattr(client.cred, "auth_state_override", None) != "expired"
    )
    checks["auth"] = {"ok": has_cred}
    if not has_cred:
        errors.append("AUTH_REQUIRED: 未检测到有效云端登录凭据（请先运行 `bugx cloud auth login` 或配置 API Key）")

    # 2. project_key 绑定校验
    project_key, key_source = resolve_campaign_project_key(root)
    proj_ok = bool(project_key)
    checks["project_binding"] = {"ok": proj_ok, "project_key": project_key, "source": key_source}
    if not proj_ok:
        errors.append("PROJECT_NOT_BOUND: 缺少跨设备一致的 project_key（请绑定 Git remote.origin 或先执行 `bugx cloud projects register`）")

    # 3. 干净工作树 + 确定 tree_oid
    tree_state = compute_repo_tree_state(root)
    checks["clean_worktree"] = {
        "ok": bool(tree_state["ok"]),
        "tree_oid": tree_state["tree_oid"],
        "dirty_files": tree_state["dirty_files"],
    }
    if not tree_state["ok"]:
        errors.append(f"DIRTY_WORKTREE: {tree_state['error']}")

    # 4. 覆盖清单非空与摘要一致性
    clean_units = sorted({str(u).strip() for u in unit_ids if str(u).strip()})
    digest = compute_manifest_digest(clean_units) if clean_units else ""
    manifest_ok = bool(clean_units and digest)
    checks["manifest_digest"] = {"ok": manifest_ok, "unit_count": len(clean_units), "digest": digest}
    if not manifest_ok:
        errors.append("INVALID_MANIFEST: 覆盖清单为空，无法加入协同挖掘")

    # 5. 引擎最低版本/Build 兼容性
    engine_build = current_build_id()
    build_ok = engine_build >= int(min_engine_build or 0)
    checks["engine_build"] = {"ok": build_ok, "current": engine_build, "required_min": int(min_engine_build or 0)}
    if not build_ok:
        errors.append(
            f"ENGINE_BUILD_TOO_OLD: 当前引擎 Build {engine_build} 低于协同要求最小 Build {min_engine_build}，请升级 BugX"
        )

    return JoinGateResult(
        ok=(len(errors) == 0),
        checks=checks,
        errors=errors,
        project_key=project_key,
        tree_oid=str(tree_state.get("tree_oid") or ""),
        manifest_digest=digest,
        device_id=get_device_id(),
        engine_build=engine_build,
    )


def _safe_read_json(path: Path) -> Any:
    reject_symlink_components(path)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def read_campaign_binding(
    state_path: Path,
    *,
    expected_lifecycle_id: str | None = None,
) -> dict[str, Any] | None:
    """安全读取 Supervisor 同目录的 `campaign-binding.json` sidecar（DOC-023 强校验 participant_id 与 lease_epoch）。"""
    bpath = binding_path_for_state(state_path)
    try:
        data = _safe_read_json(bpath)
    except (AtomicWriteError, OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if (
        int(data.get("schema_version") or 0) != CAMPAIGN_BINDING_SCHEMA
        or not data.get("campaign_id")
        or not str(data.get("participant_id") or "").strip()
        or int(data.get("lease_epoch") or 0) <= 0
        or not isinstance(data.get("allocated_units"), list)
    ):
        return None
    if expected_lifecycle_id and data.get("lifecycle_id") and str(data["lifecycle_id"]) != str(expected_lifecycle_id):
        return None
    return data


def read_bound_allocated_units(
    root: Path,
    state_path: Path | None = None,
    *,
    expected_lifecycle_id: str | None = None,
) -> set[str] | None:
    """若当前生命周期已绑定云端协同分配子集 `S`，返回集合 `S`；单机模式返回 `None`。"""
    sp = state_path or resolve_active_state_path(root)
    if sp is None:
        return None
    binding = read_campaign_binding(sp, expected_lifecycle_id=expected_lifecycle_id)
    if not binding:
        return None
    units = {str(u).strip() for u in binding.get("allocated_units") or [] if str(u).strip()}
    return units


def _write_binding(state_path: Path, payload: dict[str, Any]) -> None:
    bpath = binding_path_for_state(state_path)
    reject_symlink_components(bpath)
    bpath.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(bpath, payload, mode=0o600, indent=2)


def _write_latest_pointer(root: Path, payload: dict[str, Any]) -> None:
    target = Path(root).resolve() / CAMPAIGN_LATEST_REL
    reject_symlink_components(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, payload, mode=0o600, indent=2)


def _save_overview_cache(root: Path, overview: Mapping[str, Any]) -> None:
    target = Path(root).resolve() / CAMPAIGN_OVERVIEW_CACHE_REL
    try:
        reject_symlink_components(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(overview)
        payload["cached_at"] = round(time.time(), 3)
        atomic_write_json(target, payload, mode=0o600, indent=2)
    except (AtomicWriteError, OSError, ValueError):
        pass


def load_overview_cache(root: Path) -> dict[str, Any] | None:
    target = Path(root).resolve() / CAMPAIGN_OVERVIEW_CACHE_REL
    try:
        data = _safe_read_json(target)
        return data if isinstance(data, dict) else None
    except (AtomicWriteError, OSError, ValueError):
        return None


def _read_queue_locked(path: Path) -> list[dict[str, Any]]:
    reject_symlink_components(path)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("items"), list):
            return [item for item in raw["items"] if isinstance(item, dict)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _write_queue_locked(path: Path, items: list[dict[str, Any]]) -> None:
    reject_symlink_components(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        path,
        {"schema_version": CAMPAIGN_BINDING_SCHEMA, "items": items},
        mode=0o600,
        indent=2,
    )


def enqueue_campaign_events_for_state(
    state_path: Path,
    *,
    unit_statuses: Mapping[str, str],
    finding_fingerprints: Mapping[str, Sequence[str]] | None = None,
    checkpoint_id: str = "",
    action: str = "report",
    lifecycle_id: str = "",
    target_fingerprint: str = "",
) -> int:
    """在 Supervisor 锁外向本地 `campaign-outbox.json` 幂等追加待同步上报（零网络调用）。"""
    binding = read_campaign_binding(state_path)
    if not binding:
        return 0
    campaign_id = str(binding.get("campaign_id") or "").strip()
    device_id = str(binding.get("device_id") or get_device_id()).strip()
    participant_id = str(binding.get("participant_id") or "").strip()
    lease_id = str(binding.get("lease_id") or "").strip()
    lease_epoch = int(binding.get("lease_epoch") or 0)
    if not campaign_id or not participant_id or not unit_statuses:
        return 0

    new_events: list[dict[str, Any]] = []
    fp_map = finding_fingerprints or {}
    for raw_uid, raw_status in sorted(unit_statuses.items()):
        uid = str(raw_uid).strip()
        st = str(raw_status).strip().lower()
        if not uid:
            continue
        if action == "revert":
            wire_action = "revert"
            wire_status = "reverted"
        elif st in TERMINAL_OR_RETRY_STATUSES:
            wire_action = "report"
            wire_status = st
        else:
            continue
        fps = sorted({str(fp).strip() for fp in (fp_map.get(uid) or []) if str(fp).strip()})
        digest_seed = json.dumps(
            {
                "campaign_id": campaign_id,
                "device_id": device_id,
                "unit_id": uid,
                "action": wire_action,
                "status": wire_status,
                "checkpoint_id": str(checkpoint_id or ""),
                "fps": fps,
                "target": str(target_fingerprint or ""),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        cp_digest = hashlib.sha256(digest_seed.encode("utf-8")).hexdigest()
        idem_key = f"idem_{cp_digest[:32]}"
        new_events.append({
            "campaign_id": campaign_id,
            "device_id": device_id,
            "participant_id": participant_id,
            "idempotency_key": idem_key,
            "lifecycle_id": str(lifecycle_id or binding.get("lifecycle_id") or ""),
            "unit_id": uid,
            "action": wire_action,
            "status": wire_status,
            "checkpoint_id": str(checkpoint_id or ""),
            "lease_id": lease_id,
            "lease_epoch": lease_epoch,
            "target_fingerprint": str(target_fingerprint or ""),
            "checkpoint_digest": cp_digest,
            "finding_fingerprints": fps,
            "enqueued_at": round(time.time(), 3),
        })
    if not new_events:
        return 0

    outbox_path = outbox_path_for_state(state_path)
    reject_symlink_components(outbox_path)
    with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
        existing = _read_queue_locked(outbox_path)
        existing_keys = {str(item.get("idempotency_key") or "") for item in existing}
        added = 0
        for ev in new_events:
            if ev["idempotency_key"] not in existing_keys:
                existing.append(ev)
                existing_keys.add(ev["idempotency_key"])
                added += 1
        if added:
            _write_queue_locked(outbox_path, existing)
        return added


def enqueue_from_supervisor_commit(
    state_path: Path,
    state: Any,
    *,
    coverage_delta: Mapping[str, str],
    checkpoint_id: str,
    action: str = "report",
) -> int:
    """供 `checkpoint_handler` / `finding_workflow` 在 `_mutate` 锁释放后调用。"""
    try:
        if not binding_path_for_state(state_path).exists():
            return 0
    except OSError:
        return 0

    findings = getattr(state, "findings", None) or []
    fp_by_unit: dict[str, set[str]] = {}
    for f in findings:
        if not isinstance(f, Mapping):
            continue
        fp = str(f.get("fingerprint") or f.get("id") or "").strip()
        if not fp:
            continue
        unit_refs: list[str] = []
        for k in ("unit_id", "coverage_unit", "scope_unit"):
            v = str(f.get(k) or "").strip()
            if v:
                unit_refs.append(v)
        for u in unit_refs:
            fp_by_unit.setdefault(u, set()).add(fp)
        # 若 finding 未显式携带 unit_id，但 checkpoint 只提交了单单元，保守不瞎挂其它单元；
        # 仅当 coverage_delta 恰好为单单元且该 finding 本次提交时挂入。
        if not unit_refs and len(coverage_delta) == 1 and checkpoint_id and f.get("checkpoint_id") == checkpoint_id:
            only_unit = next(iter(coverage_delta.keys()))
            fp_by_unit.setdefault(only_unit, set()).add(fp)

    return enqueue_campaign_events_for_state(
        state_path,
        unit_statuses=coverage_delta,
        finding_fingerprints={u: sorted(s) for u, s in fp_by_unit.items()},
        checkpoint_id=checkpoint_id,
        action=action,
        lifecycle_id=str(getattr(state, "round_id", "") or ""),
        target_fingerprint=str(getattr(state, "target_fingerprint", "") or ""),
    )


def _append_dead_letter(dl_path: Path, bad_items: list[dict[str, Any]], reason: str) -> None:
    if not bad_items:
        return
    reject_symlink_components(dl_path)
    with file_lock(sidecar_lock_path(dl_path), shared=False, mode="wait", timeout=15.0):
        current = _read_queue_locked(dl_path)
        now = round(time.time(), 3)
        for item in bad_items:
            entry = dict(item)
            entry["dead_letter_reason"] = reason
            entry["dead_letter_at"] = now
            current.append(entry)
        _write_queue_locked(dl_path, current)


def _build_wire_report(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "idempotency_key": item["idempotency_key"],
        "participant_id": item.get("participant_id") or "",
        "lifecycle_id": item.get("lifecycle_id") or "",
        "unit_id": item["unit_id"],
        "action": item.get("action") or "report",
        "status": item.get("status") or "",
        "checkpoint_id": item.get("checkpoint_id") or "",
        "lease_id": item.get("lease_id") or "",
        "lease_epoch": int(item.get("lease_epoch") or 0),
        "target_fingerprint": item.get("target_fingerprint") or "",
        "checkpoint_digest": item.get("checkpoint_digest") or "",
        "finding_fingerprints": list(item.get("finding_fingerprints") or []),
    }


def flush_campaign_outbox(
    root: Path,
    *,
    state_path: Path | None = None,
    client: CloudClient | None = None,
    batch_size: int = 50,
) -> dict[str, Any]:
    """按严格三泳道 FIFO 排干覆盖、Finding 与 Attack Graph 出站队列。"""
    root = Path(root).resolve()
    sp = state_path or resolve_active_state_path(root)
    if sp is None:
        return {"status": "no_active_campaign", "sent": 0, "pending": 0, "dead_letter": 0}
    outbox_path = outbox_path_for_state(sp)
    dl_path = dead_letter_path_for_state(sp)
    reject_symlink_components(outbox_path)

    cli = client or CloudClient()
    from core.cloud_sync.campaign_doc023 import flush_attack_graph_outbox, flush_finding_outbox

    finding_flush = flush_finding_outbox(sp, client=cli)
    graph_flush = flush_attack_graph_outbox(sp, client=cli)

    with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
        snapshot = _read_queue_locked(outbox_path)
    if not snapshot:
        with file_lock(sidecar_lock_path(dl_path), shared=False, mode="wait", timeout=15.0):
            dl_count = len(_read_queue_locked(dl_path))
        return {
            "status": "empty",
            "sent": 0,
            "pending": 0,
            "dead_letter": dl_count,
            "finding_flush": finding_flush,
            "graph_flush": graph_flush,
        }
    sent_count = 0
    dead_count = 0
    last_error = ""
    transient_stopped = False

    # 按 campaign_id 保持 FIFO 相邻批次发送，避免跨 campaign 乱序
    idx = 0
    while idx < len(snapshot) and not transient_stopped:
        cid = str(snapshot[idx].get("campaign_id") or "")
        device_id = str(snapshot[idx].get("device_id") or get_device_id())
        batch: list[dict[str, Any]] = []
        while (
            idx < len(snapshot)
            and len(batch) < max(1, min(batch_size, 200))
            and str(snapshot[idx].get("campaign_id") or "") == cid
            and str(snapshot[idx].get("device_id") or "") == device_id
        ):
            batch.append(snapshot[idx])
            idx += 1

        wire_reports = [_build_wire_report(item) for item in batch]
        res = cli.submit_campaign_reports(cid, {"device_id": device_id, "reports": wire_reports})
        if res.ok:
            acked_keys = {item["idempotency_key"] for item in batch}
            with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
                cur = _read_queue_locked(outbox_path)
                remaining = [it for it in cur if str(it.get("idempotency_key") or "") not in acked_keys]
                _write_queue_locked(outbox_path, remaining)
            sent_count += len(batch)
            continue

        status_code = res.status or 0
        # 永久性业务拒绝（400/403/404/409/422）：逐条探测或整批进死信以避免阻塞 FIFO 队列。
        # 当 batch>1 时逐条重放以仅隔离有毒条目、保留合法条目继续出队。
        if 400 <= status_code < 500 and status_code not in {401, 408, 425, 429}:
            if len(batch) > 1:
                for single in batch:
                    sres = cli.submit_campaign_reports(
                        cid,
                        {"device_id": device_id, "reports": [_build_wire_report(single)]},
                    )
                    key_set = {single["idempotency_key"]}
                    if sres.ok:
                        with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
                            cur = _read_queue_locked(outbox_path)
                            _write_queue_locked(
                                outbox_path,
                                [it for it in cur if str(it.get("idempotency_key") or "") not in key_set],
                            )
                        sent_count += 1
                    elif 400 <= (sres.status or 0) < 500 and (sres.status or 0) not in {401, 408, 425, 429}:
                        _append_dead_letter(dl_path, [single], sres.error or f"http_{sres.status}")
                        with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
                            cur = _read_queue_locked(outbox_path)
                            _write_queue_locked(
                                outbox_path,
                                [it for it in cur if str(it.get("idempotency_key") or "") not in key_set],
                            )
                        dead_count += 1
                    else:
                        last_error = sres.error or f"http_{sres.status}"
                        transient_stopped = True
                        break
            else:
                reason = res.error or f"http_{status_code}"
                _append_dead_letter(dl_path, batch, reason)
                acked_keys = {item["idempotency_key"] for item in batch}
                with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
                    cur = _read_queue_locked(outbox_path)
                    _write_queue_locked(
                        outbox_path,
                        [it for it in cur if str(it.get("idempotency_key") or "") not in acked_keys],
                    )
                dead_count += len(batch)
                last_error = reason
        else:
            last_error = res.error or f"http_{status_code or 'network_error'}"
            transient_stopped = True

    with file_lock(sidecar_lock_path(outbox_path), shared=False, mode="wait", timeout=15.0):
        pending_after = len(_read_queue_locked(outbox_path))
    with file_lock(sidecar_lock_path(dl_path), shared=False, mode="wait", timeout=15.0):
        dl_total = len(_read_queue_locked(dl_path))
    return {
        "status": "degraded_pending" if pending_after > 0 else ("dead_lettered" if dead_count > 0 else "flushed"),
        "sent": sent_count,
        "pending": pending_after,
        "dead_letter": dl_total,
        "dead_letter_added": dead_count,
        "error": last_error,
        "finding_flush": finding_flush,
        "graph_flush": graph_flush,
    }


def _extract_data(res: Any) -> dict[str, Any]:
    if isinstance(res.data, dict) and isinstance(res.data.get("data"), dict):
        return res.data["data"]
    return res.data if isinstance(res.data, dict) else {}


def pre_join_and_claim(
    root: Path,
    *,
    unit_ids: Sequence[str],
    state_path: Path,
    lifecycle_id: str | None = None,
    round_id: str | None = None,
    client: CloudClient | None = None,
    claim_limit: int | None = None,
) -> dict[str, Any]:
    """在 `pre` 阶段加入/恢复协同 Campaign，并为本设备原子认领互斥工作子集。"""
    root = Path(root).resolve()
    cli = client or CloudClient()

    # 1) 下一轮 pre 启动前先排干上次可能滞留的本地 outbox（如上轮网络曾中断）
    prior_flush = flush_campaign_outbox(root, client=cli)

    # 2) 执行 5 项硬准入条件检查
    gate = evaluate_join_gate(root, cli, unit_ids=unit_ids)
    if not gate.ok:
        return {
            "status": "gate_blocked",
            "errors": gate.errors,
            "checks": gate.checks,
            "prior_flush": prior_flush,
        }

    clean_units = sorted({str(u).strip() for u in unit_ids if str(u).strip()})
    # 3) 创建或幂等加入当前 commit × 清单的全局 Campaign
    ensure_res = cli.ensure_campaign({
        "project_key": gate.project_key,
        "tree_oid": gate.tree_oid,
        "manifest_digest": gate.manifest_digest,
        "unit_ids": clean_units,
        "min_engine_build": gate.engine_build,
    })
    if not ensure_res.ok:
        return {
            "status": "ensure_failed",
            "errors": [ensure_res.error or f"服务端创建/加入 Campaign 失败 (http={ensure_res.status})"],
            "http_status": ensure_res.status,
            "prior_flush": prior_flush,
        }
    ensure_data = _extract_data(ensure_res)
    campaign = ensure_data.get("campaign") or {}
    campaign_id = str(campaign.get("campaign_id") or "").strip()
    server_min_build = int(campaign.get("min_engine_build") or 0)
    if not campaign_id:
        return {
            "status": "ensure_failed",
            "errors": ["服务端返回缺少 campaign_id"],
            "prior_flush": prior_flush,
        }
    if gate.engine_build < server_min_build:
        return {
            "status": "gate_blocked",
            "errors": [
                f"ENGINE_BUILD_TOO_OLD: 当前引擎 Build {gate.engine_build} 低于服务端 Campaign 要求 {server_min_build}"
            ],
            "prior_flush": prior_flush,
        }

    from core.cloud_sync.campaign_doc023 import (
        _git_nearest_ancestor_commit,
        build_participant_id,
        compute_safe_tree_diff_inheritance,
        refresh_finding_arbitration_cache,
        save_inherited_coverage_proofs,
    )
    participant_id = build_participant_id(gate.device_id, lifecycle_id, worktree_root=root)

    # 3.5) DOC-023 设计项 3：先查跨 Commit 增量覆盖继承，再认领剩余单元
    inherited_set: set[str] = set()
    if not bool(campaign.get("inheritance_sealed")):
        prev_tree = _git_nearest_ancestor_commit(root)
        unchanged, invalidated, _ = compute_safe_tree_diff_inheritance(root, prev_tree, gate.tree_oid, clean_units)
        if prev_tree and (unchanged or invalidated):
            inh_res = cli.query_cross_commit_inheritance(
                campaign_id,
                {
                    "device_id": gate.device_id,
                    "participant_id": participant_id,
                    "prev_tree_oid": prev_tree,
                    "curr_tree_oid": gate.tree_oid,
                    "unchanged_candidate_units": unchanged,
                    "invalidated_units": invalidated,
                },
            )
            if inh_res.ok:
                inh_data = _extract_data(inh_res)
                inh_rows = list(inh_data.get("inherited_units") or [])
                if inh_rows:
                    from core.supervisor_types.target_fingerprint import workspace_fingerprint
                    tfp = workspace_fingerprint(root)
                    save_inherited_coverage_proofs(state_path, target_fingerprint=tfp, inherited_units=inh_rows)
                    inherited_set = {str(r.get("unit_id") or "").strip() for r in inh_rows if str(r.get("unit_id") or "").strip()}
                    try:
                        from core.supervisor.shared_coverage import record_shared_coverage
                        record_shared_coverage(
                            root,
                            {uid: "covered" for uid in inherited_set},
                            target_fingerprint=tfp,
                            state_path=state_path,
                            lifecycle_id=str(lifecycle_id or ""),
                        )
                    except Exception:
                        pass
    elif bool(campaign.get("inheritance_sealed")):
        inh_res = cli.query_cross_commit_inheritance(
            campaign_id,
            {
                "device_id": gate.device_id,
                "participant_id": participant_id,
                "prev_tree_oid": "",
                "curr_tree_oid": gate.tree_oid,
                "unchanged_candidate_units": [],
                "invalidated_units": [],
            },
        )
        if inh_res.ok:
            inh_data = _extract_data(inh_res)
            inh_rows = list(inh_data.get("inherited_units") or [])
            if inh_rows:
                from core.supervisor_types.target_fingerprint import workspace_fingerprint
                tfp = workspace_fingerprint(root)
                save_inherited_coverage_proofs(state_path, target_fingerprint=tfp, inherited_units=inh_rows)
                inherited_set = {str(r.get("unit_id") or "").strip() for r in inh_rows if str(r.get("unit_id") or "").strip()}

    # 刷新 Finding 仲裁缓存
    refresh_finding_arbitration_cache(state_path, client=cli)

    # 4) 检查同一 lifecycle 是否已有绑定（断点续扫先 renew 现有 lease）
    existing = read_campaign_binding(state_path, expected_lifecycle_id=lifecycle_id)
    if existing and existing.get("campaign_id") == campaign_id and existing.get("lease_id"):
        lease_id = str(existing["lease_id"])
        renew_res = cli.renew_campaign_lease(campaign_id, {
            "device_id": gate.device_id,
            "participant_id": participant_id,
            "lease_id": lease_id,
        })
        if renew_res.ok:
            renew_data = _extract_data(renew_res)
            if int(renew_data.get("renewed_count") or 0) > 0:
                allocated = [str(u) for u in existing.get("allocated_units") or [] if str(u).strip()]
                _refresh_overview_quiet(root, cli, campaign_id)
                return {
                    "status": "resumed_renewed",
                    "campaign_id": campaign_id,
                    "device_id": gate.device_id,
                    "participant_id": participant_id,
                    "lease_id": lease_id,
                    "lease_epoch": int(renew_data.get("lease_epoch") or existing.get("lease_epoch") or 1),
                    "allocated_units": allocated,
                    "inherited_units": sorted(inherited_set),
                    "serial_exception": 0 < len(allocated) < 2,
                    "prior_flush": prior_flush,
                }

    # 5) 计算错峰候选顺序列并渐进式原子认领（排除已跨 commit 继承单元）
    claim_pool = [u for u in clean_units if u not in inherited_set]
    ranked = rank_candidate_units(claim_pool, campaign_id, participant_id)
    max_inflight = int(campaign.get("max_inflight_per_device") or 8)
    cpu_bound = max(2, min(max_inflight, os.cpu_count() or 4))
    req_limit = int(claim_limit) if (claim_limit and claim_limit > 0) else min(max_inflight, cpu_bound)
    claim_res = cli.claim_campaign_units(campaign_id, {
        "device_id": gate.device_id,
        "participant_id": participant_id,
        "candidates": ranked,
        "limit": min(req_limit, max_inflight) if max_inflight > 0 else req_limit,
    })
    if not claim_res.ok:
        return {
            "status": "claim_failed",
            "errors": [claim_res.error or f"服务端认领单元失败 (http={claim_res.status})"],
            "campaign_id": campaign_id,
            "http_status": claim_res.status,
            "prior_flush": prior_flush,
        }
    claim_data = _extract_data(claim_res)
    claimed_units = [str(u) for u in (claim_data.get("claimed_units") or []) if str(u).strip()]
    lease_id = str(claim_data.get("lease_id") or "")
    lease_epoch = max(1, int(claim_data.get("lease_epoch") or 1))

    ov = _refresh_overview_quiet(root, cli, campaign_id)
    if not claimed_units:
        return {
            "status": "empty_allocation",
            "campaign_id": campaign_id,
            "device_id": gate.device_id,
            "participant_id": participant_id,
            "allocated_units": [],
            "inherited_units": sorted(inherited_set),
            "all_units_terminal": bool((ov or {}).get("all_units_terminal")),
            "overview": ov,
            "prior_flush": prior_flush,
        }

    binding_payload = {
        "schema_version": CAMPAIGN_BINDING_SCHEMA,
        "campaign_id": campaign_id,
        "project_key": gate.project_key,
        "tree_oid": gate.tree_oid,
        "manifest_digest": gate.manifest_digest,
        "device_id": gate.device_id,
        "participant_id": participant_id,
        "lease_id": lease_id,
        "lease_epoch": lease_epoch,
        "lease_expires_at": claim_data.get("lease_expires_at"),
        "lifecycle_id": str(lifecycle_id or ""),
        "round_id": str(round_id or ""),
        "allocated_units": claimed_units,
        "state_path": str(state_path),
        "created_at": round(time.time(), 3),
    }
    _write_binding(state_path, binding_payload)
    _write_latest_pointer(root, {
        "campaign_id": campaign_id,
        "project_key": gate.project_key,
        "tree_oid": gate.tree_oid,
        "device_id": gate.device_id,
        "participant_id": participant_id,
        "lease_id": lease_id,
        "lifecycle_id": str(lifecycle_id or ""),
        "state_path": str(state_path),
        "updated_at": round(time.time(), 3),
    })
    return {
        "status": "claimed",
        "campaign_id": campaign_id,
        "device_id": gate.device_id,
        "participant_id": participant_id,
        "lease_id": lease_id,
        "lease_epoch": lease_epoch,
        "allocated_units": claimed_units,
        "inherited_units": sorted(inherited_set),
        "serial_exception": len(claimed_units) < 2,
        "overview": ov,
        "prior_flush": prior_flush,
    }


def _refresh_overview_quiet(root: Path, client: CloudClient, campaign_id: str) -> dict[str, Any] | None:
    try:
        res = client.get_campaign_status(campaign_id=campaign_id)
        if res.ok:
            ov = _extract_data(res)
            if ov:
                _save_overview_cache(root, ov)
                return ov
    except Exception:
        pass
    return None
