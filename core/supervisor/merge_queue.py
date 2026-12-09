#!/usr/bin/env python3
"""core/supervisor/merge_queue.py - 单写者串行合并队列、Post-Rebase 语义复验与热点派生文件守卫 (DOC-010 S3/S5)。

设计要点：
1. **严格串行（``merge.lock``）**：位于全局锁序最高位，同一时刻仅允许一个合并协调者执行
   rebase / verify / fast-forward，消除多宿主同时合入造成的竞争与丢失更新。
2. **集成分支原子推进**：通过 ``git update-ref <integration_ref> <new_head> <old_head>``
   做 Git 原生 CAS 快进，绝不触碰或覆盖用户当前脏主工作树。
3. **Post-Rebase 语义冲突拦截**：文本 rebase 无冲突不代表逻辑无冲突；在推进集成分支前
   于 worktree 内运行 shell-free ``verify_command``，失败立即拦截并退回。
4. **热点派生文件单写者收敛（S5）**：对 ``core/engine-integrity.json`` 等全局热点文件，
   并发分支不得直接携带冲突修改；配置单写者重算钩子时自动用基线剥离并在 rebase 后统一重算一次。
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core import secure_atomic
from core.supervisor import project_file_leases, worktree_manager
from core.supervisor_types.exceptions import SupervisorError, WorkspacePathError

_SCHEMA_VERSION = 1
_QUEUE_FILENAME = "merge-queue.json"
_MERGE_LOCK_FILENAME = "merge.lock"

STATUS_QUEUED = "QUEUED"
STATUS_REBASING = "REBASING"
STATUS_VERIFYING = "VERIFYING"
STATUS_MERGED = "MERGED"
STATUS_MERGE_CONFLICT = "MERGE_CONFLICT"
STATUS_POST_REBASE_VERIFY_FAILED = "POST_REBASE_VERIFY_FAILED"
STATUS_HOTSPOT_FILE_MODIFIED = "HOTSPOT_FILE_MODIFIED"
STATUS_UNCOMMITTED_WORKTREE_CHANGES = "UNCOMMITTED_WORKTREE_CHANGES"
STATUS_NEEDS_HUMAN_MERGE = "NEEDS_HUMAN_MERGE"
STATUS_CANCELLED = "CANCELLED"

PENDING_MERGE_STATUSES = frozenset({STATUS_QUEUED, STATUS_REBASING, STATUS_VERIFYING})

DEFAULT_DERIVED_HOTSPOT_PATHS: tuple[str, ...] = (
    "core/engine-integrity.json",
    "core/bundled_docs/manifest.json",
)


class MergeQueueError(SupervisorError):
    """Raised when a merge queue request is invalid or cannot proceed safely."""


def merge_queue_path(workspace_root: Path, *, state_path: Path | None = None) -> Path:
    del state_path
    root = Path(workspace_root).resolve()
    bugx_dir = root / ".bugx"
    if bugx_dir.is_symlink():
        raise MergeQueueError(f".bugx 不能为符号链接: {bugx_dir}")
    return bugx_dir / "state" / _QUEUE_FILENAME


def merge_lock_path(workspace_root: Path, *, state_path: Path | None = None) -> Path:
    del state_path
    root = Path(workspace_root).resolve()
    bugx_dir = root / ".bugx"
    if bugx_dir.is_symlink():
        raise MergeQueueError(f".bugx 不能为符号链接: {bugx_dir}")
    return bugx_dir / "locks" / _MERGE_LOCK_FILENAME


def _git(cwd: Path, *args: str, timeout: float = 60.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)
    return proc.returncode, (proc.stdout or ""), (proc.stderr or "")


def _normalize_verify_command(command: Sequence[str] | None) -> list[str] | None:
    if command is None:
        return None
    if isinstance(command, (str, bytes)):
        raise MergeQueueError("verify_command 必须是 argv 字符串数组，禁止传 shell 字符串")
    argv = [str(part) for part in command]
    if not argv or len(argv) > 64 or any(not part.strip() for part in argv):
        raise MergeQueueError("verify_command 必须是 1~64 项非空 argv 数组")
    return argv


def _read_queue_unlocked(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise WorkspacePathError(f"拒绝读取符号链接合并队列: {path}")
    if not path.is_file():
        return {
            "schema_version": _SCHEMA_VERSION,
            "integration_branch": None,
            "items": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {
            "schema_version": _SCHEMA_VERSION,
            "integration_branch": None,
            "items": [],
        }
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return {
            "schema_version": _SCHEMA_VERSION,
            "integration_branch": None,
            "items": [],
        }
    return data


def _write_queue_unlocked(path: Path, payload: Mapping[str, Any], now: float) -> None:
    if path.is_symlink():
        raise WorkspacePathError(f"拒绝写入符号链接合并队列: {path}")
    out = dict(payload)
    out["schema_version"] = _SCHEMA_VERSION
    out["updated_at"] = float(now)
    secure_atomic.atomic_write_json(path, out, mode=0o600, parent_mode=0o700, indent=2)


def enqueue_merge_request(
    workspace_root: Path,
    *,
    lease_id: str,
    worker_id: str,
    worktree_path: str | Path,
    worktree_branch: str,
    base_head: str,
    finding_ids: Iterable[str] = (),
    verify_command: Sequence[str] | None = None,
    owner_host_id: str | None = None,
    session_id: str | None = None,
    request_id: str | None = None,
    max_attempts: int = 3,
    artifact_root: str | None = None,
    state_path: Path | None = None,
    now: float | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Enqueue a verified fix worktree into the project-level serial merge queue."""
    root = Path(workspace_root).resolve()
    lid = str(lease_id or "").strip()
    wid = str(worker_id or "").strip()
    if not lid or not wid:
        raise MergeQueueError("lease_id 与 worker_id 均不能为空")
    branch = worktree_manager.validate_branch_name(worktree_branch)
    wt = Path(worktree_path).resolve(strict=False)
    if wt == root or root in wt.parents or wt.is_symlink():
        raise MergeQueueError(f"非法 worktree_path（禁止与主工作树重合或使用软链）: {wt}")
    argv = _normalize_verify_command(verify_command)
    attempts_cap = max(1, min(10, int(max_attempts)))
    ts = time.time() if now is None else float(now)

    qpath = merge_queue_path(root, state_path=state_path)
    lpath = merge_lock_path(root, state_path=state_path)
    with secure_atomic.file_lock(lpath, shared=False, mode="wait", timeout=timeout):
        queue = _read_queue_unlocked(qpath)
        items: list[dict[str, Any]] = [
            dict(it) for it in queue.get("items", []) if isinstance(it, Mapping)
        ]
        # Idempotent re-enqueue for the same (lease_id, worktree_branch) or request_id
        for existing in items:
            if (
                (request_id and existing.get("request_id") == request_id)
                or (existing.get("lease_id") == lid and existing.get("worktree_branch") == branch)
            ):
                if existing.get("status") in {
                    STATUS_MERGE_CONFLICT,
                    STATUS_POST_REBASE_VERIFY_FAILED,
                    STATUS_HOTSPOT_FILE_MODIFIED,
                    STATUS_UNCOMMITTED_WORKTREE_CHANGES,
                } and int(existing.get("attempts", 0)) < int(existing.get("max_attempts", attempts_cap)):
                    existing["status"] = STATUS_QUEUED
                    existing["verify_command"] = argv if argv is not None else existing.get("verify_command")
                    existing["updated_at"] = ts
                    queue["items"] = items
                    _write_queue_unlocked(qpath, queue, ts)
                return dict(existing)

        rid = str(request_id).strip() if request_id else f"mq-{uuid.uuid4().hex[:12]}"
        entry: dict[str, Any] = {
            "request_id": rid,
            "lease_id": lid,
            "worker_id": wid,
            "owner_host_id": (str(owner_host_id).strip() if isinstance(owner_host_id, str) and owner_host_id.strip() else None),
            "session_id": (str(session_id).strip() if isinstance(session_id, str) and session_id.strip() else None),
            "worktree_path": str(wt),
            "worktree_branch": branch,
            "base_head": str(base_head).strip(),
            "finding_ids": sorted({str(f).strip() for f in finding_ids if str(f).strip()}),
            "verify_command": argv,
            "artifact_root": artifact_root,
            "status": STATUS_QUEUED,
            "attempts": 0,
            "max_attempts": attempts_cap,
            "enqueued_at": ts,
            "updated_at": ts,
            "merged_commit": None,
            "changed_files": [],
            "conflict_files": [],
            "last_error": None,
        }
        items.append(entry)
        queue["items"] = items
        if session_id and not queue.get("integration_branch"):
            queue["integration_branch"] = worktree_manager.integration_branch_name(session_id)
        _write_queue_unlocked(qpath, queue, ts)
        return dict(entry)


def _changed_files_between(cwd: Path, base_ref: str, head_ref: str) -> list[str]:
    code, stdout, _ = _git(cwd, "diff", "--name-only", f"{base_ref}..{head_ref}")
    if code != 0:
        return []
    return sorted({ln.strip() for ln in stdout.splitlines() if ln.strip()})


def _uncommitted_in_worktree(wt: Path) -> list[str]:
    code, stdout, _ = _git(wt, "status", "--porcelain")
    if code != 0:
        return ["<git-status-failed>"]
    return [ln for ln in stdout.splitlines() if ln.strip()]


def _conflicted_files_in_worktree(wt: Path) -> list[str]:
    code, stdout, _ = _git(wt, "diff", "--name-only", "--diff-filter=U")
    if code != 0:
        return []
    return sorted({ln.strip() for ln in stdout.splitlines() if ln.strip()})


def _strip_hotspot_from_branch(
    wt: Path,
    *,
    base_ref: str,
    hotspot_hits: Sequence[str],
) -> tuple[bool, str]:
    """Reset modified hotspot paths on the worktree branch to *base_ref* so rebase cannot conflict."""
    if not hotspot_hits:
        return True, ""
    for rel in hotspot_hits:
        code, _, stderr = _git(wt, "checkout", base_ref, "--", rel)
        if code != 0:
            # File may not exist in base_ref (newly added hotspot); remove it from index/worktree
            code2, _, stderr2 = _git(wt, "rm", "-f", "--ignore-unmatch", "--", rel)
            if code2 != 0:
                return False, stderr2.strip() or stderr.strip()
    code, status_out, _ = _git(wt, "status", "--porcelain")
    if code == 0 and status_out.strip():
        code_c, _, stderr_c = _git(
            wt,
            "-c", "user.name=BugX MergeQueue",
            "-c", "user.email=merge-queue@bugx.local",
            "commit", "-m", "bugx(merge-queue): strip derived hotspot files before rebase",
        )
        if code_c != 0:
            return False, stderr_c.strip()
    return True, ""


def process_merge_queue(
    workspace_root: Path,
    *,
    session_id: str | None = None,
    integration_branch: str | None = None,
    derived_hotspot_paths: Iterable[str] = DEFAULT_DERIVED_HOTSPOT_PATHS,
    allow_hotspot_direct: bool = False,
    hotspot_regenerator: Callable[[Path], Any] | None = None,
    verify_timeout_seconds: float = 120.0,
    cleanup_merged_worktree: bool = True,
    state_path: Path | None = None,
    now: float | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Drain QUEUED items serially under ``merge.lock`` into the integration branch."""
    root = Path(workspace_root).resolve()
    hotspot_set = {str(p).strip().replace("\\", "/").lstrip("./") for p in derived_hotspot_paths if str(p).strip()}
    qpath = merge_queue_path(root, state_path=state_path)
    lpath = merge_lock_path(root, state_path=state_path)

    with secure_atomic.file_lock(lpath, shared=False, mode="wait", timeout=timeout):
        ts = time.time() if now is None else float(now)
        queue = _read_queue_unlocked(qpath)
        items: list[dict[str, Any]] = [
            dict(it) for it in queue.get("items", []) if isinstance(it, Mapping)
        ]
        queued_indices = [i for i, it in enumerate(items) if it.get("status") == STATUS_QUEUED]
        if not queued_indices:
            return {
                "integration_branch": queue.get("integration_branch"),
                "processed": 0,
                "merged": [],
                "failed": [],
                "remaining_pending": sum(1 for it in items if it.get("status") in PENDING_MERGE_STATUSES),
            }

        target_integration = (
            integration_branch
            or queue.get("integration_branch")
            or worktree_manager.integration_branch_name(session_id or items[queued_indices[0]].get("session_id"))
        )
        branch_name, integration_head = worktree_manager.ensure_integration_branch(
            root, session_id=session_id, branch_name=target_integration,
        )
        queue["integration_branch"] = branch_name

        merged_ids: list[str] = []
        failed_records: list[dict[str, Any]] = []

        for idx in queued_indices:
            item = items[idx]
            ts = time.time() if now is None else float(now)
            wt = Path(str(item.get("worktree_path") or "")).resolve(strict=False)
            wt_branch = str(item.get("worktree_branch") or "").strip()
            rid = str(item.get("request_id") or "")
            lid = str(item.get("lease_id") or "")
            max_attempts = max(1, int(item.get("max_attempts", 3)))

            def _fail(status_code: str, reason: str, *, conflict_files: list[str] | None = None) -> None:
                attempts = int(item.get("attempts", 0)) + 1
                item["attempts"] = attempts
                final_status = STATUS_NEEDS_HUMAN_MERGE if attempts >= max_attempts else status_code
                item["status"] = final_status
                item["last_error"] = reason
                if conflict_files is not None:
                    item["conflict_files"] = list(conflict_files)
                item["updated_at"] = ts
                failed_records.append({
                    "request_id": rid,
                    "status": final_status,
                    "reason": reason,
                    "conflict_files": item.get("conflict_files", []),
                })

            if not wt.is_dir() or wt.is_symlink() or wt == root:
                _fail(STATUS_MERGE_CONFLICT, f"worktree 不存在或不安全: {wt}")
                continue

            dirty_wt = _uncommitted_in_worktree(wt)
            if dirty_wt:
                _fail(
                    STATUS_UNCOMMITTED_WORKTREE_CHANGES,
                    f"worktree 内存在未提交改动，拒绝合入: {', '.join(dirty_wt[:5])}",
                )
                continue

            base_head = str(item.get("base_head") or "").strip() or integration_head
            changed = _changed_files_between(wt, base_head, "HEAD")
            item["changed_files"] = changed
            hotspot_hits = sorted(set(changed) & hotspot_set)

            if hotspot_hits and not allow_hotspot_direct:
                if hotspot_regenerator is None:
                    _fail(
                        STATUS_HOTSPOT_FILE_MODIFIED,
                        "并发分支直接修改了热点派生文件且未配置单写者重算器: "
                        + ", ".join(hotspot_hits),
                        conflict_files=hotspot_hits,
                    )
                    continue
                ok_strip, strip_err = _strip_hotspot_from_branch(
                    wt, base_ref=base_head, hotspot_hits=hotspot_hits,
                )
                if not ok_strip:
                    _fail(STATUS_HOTSPOT_FILE_MODIFIED, f"剥离热点派生文件失败: {strip_err}", conflict_files=hotspot_hits)
                    continue

            # 1. Rebase onto current integration_head
            item["status"] = STATUS_REBASING
            item["updated_at"] = ts
            queue["items"] = items
            _write_queue_unlocked(qpath, queue, ts)

            code_rb, _, stderr_rb = _git(wt, "rebase", integration_head)
            if code_rb != 0:
                conflicts = _conflicted_files_in_worktree(wt)
                _git(wt, "rebase", "--abort")
                _fail(
                    STATUS_MERGE_CONFLICT,
                    f"git rebase 冲突: {stderr_rb.strip()[:300]}",
                    conflict_files=conflicts,
                )
                continue

            # 2. Single-writer hotspot regeneration after rebase (S5)
            if hotspot_regenerator is not None:
                try:
                    hotspot_regenerator(wt)
                except Exception as exc:
                    _fail(STATUS_POST_REBASE_VERIFY_FAILED, f"热点派生文件单写者重算失败: {exc}")
                    continue
                dirty_after_regen = _uncommitted_in_worktree(wt)
                if dirty_after_regen:
                    _git(wt, "add", "-A")
                    code_am, _, stderr_am = _git(
                        wt,
                        "-c", "user.name=BugX MergeQueue",
                        "-c", "user.email=merge-queue@bugx.local",
                        "commit", "--amend", "--no-edit",
                    )
                    if code_am != 0:
                        _fail(STATUS_POST_REBASE_VERIFY_FAILED, f"提交重算后的热点文件失败: {stderr_am.strip()}")
                        continue

            # 3. Post-rebase verification gate (anti-semantic-conflict)
            verify_argv = item.get("verify_command")
            if isinstance(verify_argv, list) and verify_argv:
                item["status"] = STATUS_VERIFYING
                item["updated_at"] = ts
                queue["items"] = items
                _write_queue_unlocked(qpath, queue, ts)
                try:
                    proc = subprocess.run(
                        [str(a) for a in verify_argv],
                        cwd=str(wt),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=float(verify_timeout_seconds),
                        shell=False,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    _fail(STATUS_POST_REBASE_VERIFY_FAILED, f"Post-Rebase 验证执行失败/超时: {exc}")
                    continue
                if proc.returncode != 0:
                    tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-400:]
                    _fail(
                        STATUS_POST_REBASE_VERIFY_FAILED,
                        f"Post-Rebase 验证失败 (exit={proc.returncode}): {tail}",
                    )
                    continue

            # 4. Atomic CAS ref advance on integration branch (never touches main working tree)
            new_head = worktree_manager.resolve_git_head(wt, "HEAD")
            code_ref, _, stderr_ref = _git(
                root, "update-ref", f"refs/heads/{branch_name}", new_head, integration_head,
            )
            if code_ref != 0:
                _fail(STATUS_MERGE_CONFLICT, f"集成分支 CAS 推进失败: {stderr_ref.strip()}")
                continue

            integration_head = new_head
            item["status"] = STATUS_MERGED
            item["merged_commit"] = new_head
            item["conflict_files"] = []
            item["last_error"] = None
            item["updated_at"] = ts
            merged_ids.append(rid)

            # 5. Cleanup merged worktree & release project-level file leases
            if cleanup_merged_worktree:
                try:
                    worktree_manager.archive_and_remove_worktree(
                        root,
                        worktree_path=wt,
                        worktree_branch=wt_branch,
                        artifact_root=item.get("artifact_root"),
                        delete_branch=True,
                    )
                except Exception:
                    pass
            if lid:
                try:
                    project_file_leases.release_project_file_leases(
                        root, lease_ids=(lid,), state_path=state_path, now=ts,
                    )
                except Exception:
                    pass

        queue["items"] = items
        queue["integration_head"] = integration_head
        _write_queue_unlocked(qpath, queue, ts)
        return {
            "integration_branch": branch_name,
            "integration_head": integration_head,
            "processed": len(queued_indices),
            "merged": merged_ids,
            "failed": failed_records,
            "remaining_pending": sum(1 for it in items if it.get("status") in PENDING_MERGE_STATUSES),
        }


def land_integration_branch(
    workspace_root: Path,
    *,
    integration_branch: str | None = None,
    cleanup_integration: bool = True,
    state_path: Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Fast-forward the main checked-out branch from *integration_branch* ONLY if main worktree is clean."""
    root = Path(workspace_root).resolve()
    qpath = merge_queue_path(root, state_path=state_path)
    lpath = merge_lock_path(root, state_path=state_path)
    with secure_atomic.file_lock(lpath, shared=False, mode="wait", timeout=timeout):
        queue = _read_queue_unlocked(qpath)
        branch = integration_branch or queue.get("integration_branch")
        if not branch:
            return {"status": "NO_INTEGRATION_BRANCH", "landed": False}
        branch = worktree_manager.validate_branch_name(str(branch))
        dirty, dirty_files = worktree_manager.is_main_worktree_dirty(root)
        if dirty:
            return {
                "status": "MAIN_WORKTREE_DIRTY",
                "landed": False,
                "integration_branch": branch,
                "dirty_files": dirty_files[:20],
                "hint": "主工作树存在未提交改动，已保留集成分支，避免覆盖用户工作树；请清理主工作树后手工 merge。",
            }
        code, _, stderr = _git(root, "merge", "--ff-only", branch)
        if code != 0:
            return {
                "status": "FF_FAILED",
                "landed": False,
                "integration_branch": branch,
                "error": stderr.strip(),
            }
        head = worktree_manager.resolve_git_head(root, "HEAD")
        if cleanup_integration and branch.startswith("bugx/integration/"):
            _git(root, "branch", "-d", branch)
            queue["integration_branch"] = None
            _write_queue_unlocked(qpath, queue, time.time())
        return {
            "status": "LANDED",
            "landed": True,
            "integration_branch": branch,
            "head": head,
        }


def merge_queue_status(
    workspace_root: Path,
    *,
    state_path: Path | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    root = Path(workspace_root).resolve()
    qpath = merge_queue_path(root, state_path=state_path)
    if not qpath.exists():
        return {
            "path": str(qpath),
            "integration_branch": None,
            "total": 0,
            "pending_count": 0,
            "counts": {},
            "items": [],
        }
    lpath = merge_lock_path(root, state_path=state_path)
    with secure_atomic.file_lock(lpath, shared=False, mode="wait", timeout=timeout):
        queue = _read_queue_unlocked(qpath)
        items = [dict(it) for it in queue.get("items", []) if isinstance(it, Mapping)]
        counts: dict[str, int] = {}
        for it in items:
            st = str(it.get("status") or "UNKNOWN")
            counts[st] = counts.get(st, 0) + 1
        pending = sum(counts.get(st, 0) for st in PENDING_MERGE_STATUSES)
        return {
            "path": str(qpath),
            "integration_branch": queue.get("integration_branch"),
            "integration_head": queue.get("integration_head"),
            "total": len(items),
            "pending_count": pending,
            "counts": counts,
            "items": items,
        }


def has_pending_merge_requests(
    workspace_root: Path,
    *,
    state_path: Path | None = None,
) -> tuple[bool, int]:
    status = merge_queue_status(workspace_root, state_path=state_path)
    count = int(status.get("pending_count", 0))
    return (count > 0), count


__all__ = [
    "DEFAULT_DERIVED_HOTSPOT_PATHS",
    "MergeQueueError",
    "PENDING_MERGE_STATUSES",
    "STATUS_CANCELLED",
    "STATUS_HOTSPOT_FILE_MODIFIED",
    "STATUS_MERGED",
    "STATUS_MERGE_CONFLICT",
    "STATUS_NEEDS_HUMAN_MERGE",
    "STATUS_POST_REBASE_VERIFY_FAILED",
    "STATUS_QUEUED",
    "STATUS_REBASING",
    "STATUS_UNCOMMITTED_WORKTREE_CHANGES",
    "STATUS_VERIFYING",
    "enqueue_merge_request",
    "has_pending_merge_requests",
    "land_integration_branch",
    "merge_lock_path",
    "merge_queue_path",
    "merge_queue_status",
    "process_merge_queue",
]
