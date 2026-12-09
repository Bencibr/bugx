#!/usr/bin/env python3
"""core/supervisor/worktree_manager.py - 调度器统一托管的外置 Git Worktree 管理器 (DOC-010 S2)。

职责：
1. 为写任务（``write_access=True``）在被审计仓库**外部**创建独立 ``git worktree``
   与临时修复分支（``bugx/fix-<lease>``），物理隔离多宿主并发源码写入；
2. 维护专用集成分支（``bugx/integration/<session>``），主工作树有未提交改动时
   绝不直接污染用户工作树；
3. 宿主退场、租约过期、死宿主回收或合入完成后统一清理 worktree、归档未合入
   补丁（``orphan-worktree.patch``）并执行 ``git worktree prune``。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from core import secure_atomic
from core.supervisor_types.exceptions import SupervisorError

MAX_CONCURRENT_WRITE_WORKTREES = 4
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


class WorktreeError(SupervisorError):
    """Raised when a managed git worktree operation fails closed."""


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


def validate_branch_name(name: str) -> str:
    text = str(name or "").strip()
    if (
        not text
        or text.startswith("-")
        or ".." in text
        or text.endswith("/")
        or text.endswith(".lock")
        or not _BRANCH_RE.fullmatch(text)
    ):
        raise WorktreeError(f"非法 Git 分支名: {name!r}")
    return text


def _safe_slug(raw: str, fallback: str = "default") -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", str(raw or "").strip()).strip("-.")
    return (cleaned[:48] or fallback)


def worktree_base_dir(workspace_root: Path) -> Path:
    """Return the external managed worktree root for *workspace_root* (never inside root)."""
    resolved_root = Path(workspace_root).resolve()
    project_hash = hashlib.sha256(str(resolved_root).encode("utf-8")).hexdigest()[:12]
    override = os.environ.get("BUGX_WORKTREE_ROOT", "").strip()
    if override:
        parent = Path(override).expanduser().resolve()
    else:
        bugx_home = os.environ.get("BUGX_HOME", "").strip()
        home_base = Path(bugx_home).expanduser() if bugx_home else Path.home()
        parent = (home_base / ".bugx" / "worktrees").resolve()
    base = (parent / project_hash).resolve()
    if base == resolved_root or resolved_root in base.parents:
        raise WorktreeError(
            f"托管 worktree 目录禁止位于被测仓库内部: {base} (root={resolved_root})"
        )
    return base


def is_main_worktree_dirty(workspace_root: Path) -> tuple[bool, list[str]]:
    """Return ``(dirty, changed_entries)`` for *workspace_root*.

    Untracked ``.bugx/`` state directories created by BugX itself are ignored;
    any tracked modification (even under ``.bugx/``) or other untracked files
    still mark the main worktree dirty so ``land_integration_branch`` fails closed.
    """
    code, stdout, stderr = _git(Path(workspace_root).resolve(), "status", "--porcelain")
    if code != 0:
        raise WorktreeError(f"无法检查主工作树状态: {stderr.strip() or 'git status failed'}")
    lines = [
        ln for ln in stdout.splitlines()
        if ln.strip() and not (
            ln.startswith("?? ")
            and ln[3:].strip().rstrip("/") == ".bugx"
        )
    ]
    return bool(lines), lines


def resolve_git_head(workspace_root: Path, ref: str = "HEAD") -> str:
    code, stdout, stderr = _git(Path(workspace_root).resolve(), "rev-parse", "--verify", ref)
    if code != 0 or not stdout.strip():
        raise WorktreeError(f"无法解析 Git 引用 {ref!r}: {stderr.strip() or 'not a git repository'}")
    return stdout.strip()


def current_branch_name(workspace_root: Path) -> str | None:
    code, stdout, _ = _git(Path(workspace_root).resolve(), "symbolic-ref", "--short", "HEAD")
    if code != 0:
        return None
    name = stdout.strip()
    return name or None


def integration_branch_name(session_id: str | None) -> str:
    slug = _safe_slug(session_id or "default", fallback="default")
    return validate_branch_name(f"bugx/integration/{slug}")


def ensure_integration_branch(
    workspace_root: Path,
    *,
    session_id: str | None = None,
    branch_name: str | None = None,
    base_ref: str = "HEAD",
) -> tuple[str, str]:
    """Ensure the dedicated integration branch exists without altering main working tree."""
    root = Path(workspace_root).resolve()
    branch = validate_branch_name(branch_name) if branch_name else integration_branch_name(session_id)
    code, stdout, _ = _git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
    if code == 0 and stdout.strip():
        return branch, stdout.strip()
    base_head = resolve_git_head(root, base_ref)
    code, _, stderr = _git(root, "branch", branch, base_head)
    if code != 0:
        # Handle benign race where another process created the ref first
        code2, stdout2, _ = _git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
        if code2 == 0 and stdout2.strip():
            return branch, stdout2.strip()
        raise WorktreeError(f"创建集成分支 {branch} 失败: {stderr.strip()}")
    return branch, base_head


def list_managed_worktrees(workspace_root: Path) -> list[dict[str, str]]:
    """List currently registered git worktrees located under this project's managed base dir."""
    root = Path(workspace_root).resolve()
    base = worktree_base_dir(root)
    code, stdout, _ = _git(root, "worktree", "list", "--porcelain")
    if code != 0:
        return []
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        if " " in line:
            k, v = line.split(" ", 1)
            current[k.strip()] = v.strip()
        else:
            current[line.strip()] = "true"
    if current:
        entries.append(current)

    managed: list[dict[str, str]] = []
    for item in entries:
        wt = item.get("worktree")
        if not wt:
            continue
        wt_path = Path(wt).resolve(strict=False)
        if base in wt_path.parents:
            managed.append({
                "worktree_path": str(wt_path),
                "head": item.get("HEAD", ""),
                "branch": item.get("branch", "").removeprefix("refs/heads/"),
            })
    return managed


def _reclaim_orphan_worktrees(root: Path, active: list[dict[str, str]]) -> None:
    """Reclaim managed worktrees whose project file lease is dead and not pending merge."""
    if not active:
        return
    try:
        from core.supervisor import project_file_leases as _proj_leases
    except Exception:
        return
    leases_path = _proj_leases.project_leases_path(root)
    if not leases_path.exists():
        return
    live_ids: set[str] = set()
    try:
        snapshot = _proj_leases.list_project_file_leases(root, scavenge=True)
        for item in snapshot.get("leases") or ():
            lid = str(item.get("lease_id") or "").strip()
            if lid:
                live_ids.add(lid)
    except Exception:
        return

    pending_wt_paths: set[str] = set()
    pending_lease_ids: set[str] = set()
    try:
        from core.supervisor import merge_queue as _mq
        qpath = _mq.merge_queue_path(root)
        if qpath.exists():
            import json
            qdata = json.loads(qpath.read_text(encoding="utf-8"))
            for item in qdata.get("items") or ():
                if not isinstance(item, dict):
                    continue
                if item.get("status") in _mq.PENDING_MERGE_STATUSES:
                    wt = str(item.get("worktree_path") or "").strip()
                    if wt:
                        pending_wt_paths.add(str(Path(wt).resolve(strict=False)))
                    lid = str(item.get("lease_id") or "").strip()
                    if lid:
                        pending_lease_ids.add(lid)
    except Exception:
        pass

    for entry in active:
        wt_str = str(entry.get("worktree_path") or "").strip()
        if not wt_str:
            continue
        wt_resolved = str(Path(wt_str).resolve(strict=False))
        lid = Path(wt_resolved).name
        if lid in live_ids or lid in pending_lease_ids or wt_resolved in pending_wt_paths:
            continue
        try:
            archive_and_remove_worktree(
                root,
                worktree_path=wt_resolved,
                worktree_branch=entry.get("branch"),
                delete_branch=True,
            )
        except Exception:
            pass


def create_write_worktree(
    workspace_root: Path,
    *,
    lease_id: str,
    base_ref: str | None = None,
    session_id: str | None = None,
    max_active: int = MAX_CONCURRENT_WRITE_WORKTREES,
) -> dict[str, str]:
    """Create an isolated external git worktree + branch bound to *lease_id*."""
    root = Path(workspace_root).resolve()
    lid = _safe_slug(lease_id, fallback="")
    if not lid:
        raise WorktreeError("lease_id 不能为空，无法创建托管 worktree")

    base = worktree_base_dir(root)
    try:
        secure_atomic.reject_symlink_components(base.parent)
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        secure_atomic.reject_symlink_components(base)
    except secure_atomic.AtomicWriteError as exc:
        raise WorktreeError(f"托管 worktree 父目录不安全: {exc}") from exc

    # Prune stale git worktree records before enforcing concurrency cap
    _git(root, "worktree", "prune")
    active = list_managed_worktrees(root)
    if len(active) >= max(1, int(max_active)):
        _reclaim_orphan_worktrees(root, active)
        active = list_managed_worktrees(root)
    if len(active) >= max(1, int(max_active)):
        raise WorktreeError(
            f"项目并发写 worktree 数量已达上限 ({len(active)}/{max_active})；"
            "请先完成/合并或清理在途 worktree 后重试"
        )

    if base_ref:
        base_head = resolve_git_head(root, base_ref)
    elif session_id:
        _, base_head = ensure_integration_branch(root, session_id=session_id)
    else:
        base_head = resolve_git_head(root, "HEAD")

    wt_path = (base / lid).resolve(strict=False)
    if wt_path.is_symlink() or wt_path == root or root in wt_path.parents:
        raise WorktreeError(f"目标 worktree 路径不安全: {wt_path}")
    if wt_path.exists():
        raise WorktreeError(f"目标 worktree 目录已存在: {wt_path}")

    branch = validate_branch_name(f"bugx/fix-{lid[:20]}")
    code, _, stderr = _git(root, "worktree", "add", "-b", branch, str(wt_path), base_head)
    if code != 0:
        raise WorktreeError(f"创建写隔离 worktree 失败: {stderr.strip() or 'git worktree add failed'}")
    return {
        "worktree_path": str(wt_path),
        "worktree_branch": branch,
        "worktree_base_head": base_head,
    }


def archive_and_remove_worktree(
    workspace_root: Path,
    *,
    worktree_path: str | Path | None,
    worktree_branch: str | None = None,
    artifact_root: str | Path | None = None,
    delete_branch: bool = True,
) -> dict[str, Any]:
    """Archive any uncommitted worktree diff into *artifact_root* and cleanly remove worktree."""
    root = Path(workspace_root).resolve()
    result: dict[str, Any] = {
        "removed": False,
        "branch_deleted": False,
        "patch_archived": None,
    }
    if worktree_path:
        wt = Path(worktree_path).resolve(strict=False)
        if wt == root or root in wt.parents or wt.is_symlink():
            raise WorktreeError(f"拒绝清理非法 worktree 路径: {wt}")
        if wt.exists() and wt.is_dir():
            if artifact_root:
                code, diff_out, _ = _git(wt, "diff", "HEAD")
                if code == 0 and diff_out.strip():
                    art_dir = Path(artifact_root)
                    if not art_dir.is_absolute():
                        art_dir = root / art_dir
                    patch_path = art_dir / "orphan-worktree.patch"
                    try:
                        secure_atomic.atomic_write_text(
                            patch_path, diff_out, mode=0o600, parent_mode=0o700,
                        )
                        result["patch_archived"] = str(patch_path)
                    except OSError:
                        pass
            code, _, _ = _git(root, "worktree", "remove", "--force", str(wt))
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)
            _git(root, "worktree", "prune")
            result["removed"] = not wt.exists()
        else:
            _git(root, "worktree", "prune")
            result["removed"] = True

    if delete_branch and worktree_branch:
        try:
            branch = validate_branch_name(worktree_branch)
        except WorktreeError:
            branch = ""
        if branch and branch.startswith("bugx/"):
            code, _, _ = _git(root, "branch", "-D", branch)
            result["branch_deleted"] = (code == 0)
    return result


__all__ = [
    "MAX_CONCURRENT_WRITE_WORKTREES",
    "WorktreeError",
    "archive_and_remove_worktree",
    "create_write_worktree",
    "current_branch_name",
    "ensure_integration_branch",
    "integration_branch_name",
    "is_main_worktree_dirty",
    "list_managed_worktrees",
    "resolve_git_head",
    "validate_branch_name",
    "worktree_base_dir",
]
