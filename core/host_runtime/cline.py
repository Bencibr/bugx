#!/usr/bin/env python3
"""core/host_runtime/cline.py - Cline CLI 进程执行器（DOC-239 S2 续）。

**实现体**，不是声明点：事实（沙箱目录名、沙箱同步清单、provider 标签、MCP 配置
文件名、宿主名）全部来自 ``core/hosts/cline.py``；本模块只负责把这些事实落到
真实子进程上：

1. claim 级 ``.cline_data`` 沙箱建在 artifact_root 下、**仓库外**，权限 0o700；
2. 同步宿主已认证的 provider/模型/首选项文件（实体拷贝，0o600，禁软链接）；
3. 写 worker 专用 MCP 配置（``bugx-supervisor-worker`` + ``bugx-docs``）；
4. 解析 effective (provider, model) 并把沙箱 ``providers.json`` 就地自愈对齐；
5. 以 ``--auto-approve --data-dir -c --timeout`` 启动 Cline，启动前先
   ``supervisor.start_worker(process_pid=...)``，让孤儿租约回收有真实 PID。

原实现位于 ``core/worker_runtime.py``；迁移保证逐字等价（含错误文案），
只是把「宿主事实」换成了插件读取。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import core.hosts as host_plugins
from core.secure_atomic import (
    AtomicWriteError,
    atomic_write_bytes_at,
    atomic_write_text,
    open_secure_directory,
    read_regular_file,
    reject_symlink_components,
    remove_secure_directory,
)

from .common import (
    WorkerRuntimeError,
    claim_checkpoint_id,
    ensure_workspace_gitignores_bugx,
    terminate_process_group,
)

__all__ = [
    "PROVIDER_KEY",
    "SANDBOX_DIR",
    "SANDBOX_SYNC_FILES",
    "clean_legacy_workspace_sandbox",
    "execute_worker",
    "prepare_worker_sandbox",
    "resolve_model_and_provider",
    "resolve_sandbox_data_dir",
    "resolve_sandbox_layout",
]

logger = logging.getLogger(__name__)

#: 宿主名由模块名派生（``core/host_runtime/<host>.py``），实现体不写字面量。
_HOST_NAME = __name__.rsplit(".", 1)[-1]
_PLUGIN = host_plugins.get(_HOST_NAME)
if _PLUGIN is None:  # pragma: no cover - 插件被删除即导入期 fail-fast
    raise RuntimeError(f"{__name__} 需要 core/hosts/{_HOST_NAME}.py 声明；插件缺失")

_NAME = _PLUGIN.name
#: 沙箱内数据目录名（``artifact_root/<sandbox_dir>``）。
SANDBOX_DIR = _PLUGIN.worker_runtime.sandbox_dir
#: 必须同步的宿主认证/模型文件（唯一声明点是插件）。
SANDBOX_SYNC_FILES: tuple[str, ...] = tuple(_PLUGIN.worker_runtime.sandbox_sync)
#: Supervisor ``provider=`` 标签。
PROVIDER_KEY = _PLUGIN.worker_runtime.provider_key or _NAME
#: 沙箱内 MCP 配置文件名（来自插件声明的全局作用域路径，末段即文件名）。
MCP_SETTINGS_NAME = Path(_PLUGIN.mcp_write.global_scope or "").name or "cline_mcp_settings.json"

_SANDBOX_DIR_ENV = f"BUGX_{_NAME.upper()}_SANDBOX_DIR"
_SOURCE_DATA_ENV = f"{_NAME.upper()}_SOURCE_DATA_DIR"
_PROVIDER_ENVS = (f"BUGX_{_NAME.upper()}_PROVIDER", f"{_NAME.upper()}_PROVIDER")
_MODEL_ENVS = (f"BUGX_{_NAME.upper()}_MODEL", f"{_NAME.upper()}_MODEL")
_DATA_DIR_ENV = f"{_NAME.upper()}_DATA_DIR"
#: 凭据存在性探测（含第三方 provider 的通用 key；与宿主无关）。
_CREDENTIAL_ENVS = (*_PROVIDER_ENVS, f"{_NAME.upper()}_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
#: 同步进 claim 沙箱的宿主凭据/配置文件读取上限；超限视为异常宿主状态，拒绝拷贝。
_SYNC_FILE_MAX_BYTES = 4 * 1024 * 1024


def _first_env(names: tuple[str, ...]) -> str | None:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def clean_legacy_workspace_sandbox(workspace_root: Path) -> list[Path]:
    """Scan and remove legacy sandbox directories from workspace_root to prevent credential leaks."""

    cleaned: list[Path] = []
    root = workspace_root.resolve()
    bugx_link = root / ".bugx"
    # .bugx 是指向工作区外的符号链接时，rglob/rmtree 会删除 workspace_root
    # 之外的目录。清理范围必须严格限定在本工作区，拒绝符号链接入口。
    if bugx_link.is_symlink():
        return cleaned
    bugx_dir = bugx_link.resolve()
    if root not in bugx_dir.parents and bugx_dir != root:
        return cleaned
    if bugx_dir.is_dir():
        try:
            for path in list(bugx_dir.rglob(SANDBOX_DIR)):
                if not path.is_dir() or path.is_symlink():
                    continue
                try:
                    # D13：无跟随递归清理 + lstat 级物理不存在断言；目标是符号链接
                    # 或他人目录时强失败，绝不误删链接指向的受害者数据。
                    remove_secure_directory(path, root=bugx_dir)
                    cleaned.append(path)
                except (OSError, AtomicWriteError) as exc:
                    logger.warning("未能彻底删除遗留 %s: %s", SANDBOX_DIR, exc)
        except OSError as exc:
            logger.warning("清理遗留 %s 失败: %s", SANDBOX_DIR, exc)
    return cleaned


def _writable_probe(dirfd: int) -> bool:
    """在已钉住的 dirfd 内做一次原子写探针，验证该目录真的能落盘。"""
    probe = f"probe-write-{os.getpid()}"
    try:
        atomic_write_bytes_at(dirfd, probe, b"", mode=0o600)
    except OSError:
        return False
    try:
        os.unlink(probe, dir_fd=dirfd)
    except OSError:
        pass
    return True


def _sandbox_base() -> tuple[Path, Path]:
    """D13：返回 ``(沙箱基目录, 可信根)``，基目录已由安全 primitive 建立为 ``0700``。

    优先 ``~/.bugx/sandboxes/<host>``（HOME 可写时），否则退化到系统临时目录内
    的 ``bugx-sandboxes/<host>``。两条路径都经 ``open_secure_directory`` 建立：
    预建同名符号链接强失败、复用目录必须属当前 euid、最终权限强制 ``0700``
    （与 umask 无关），不再保留「mkdir + chmod」的先建后改抢占窗口。
    """
    temp_root = Path(tempfile.gettempdir())
    candidates = (
        (Path.home() / ".bugx" / "sandboxes" / _NAME, Path.home()),
        (temp_root / "bugx-sandboxes" / _NAME, temp_root),
    )
    last_error = "候选基目录均不可用"
    for base, root in candidates:
        try:
            dirfd = open_secure_directory(base, root=root, mode=0o700)
        except (OSError, AtomicWriteError) as exc:
            last_error = f"{base}: {type(exc).__name__}: {exc}"
            continue
        try:
            if _writable_probe(dirfd):
                return base, root
            last_error = f"沙箱基目录不可写: {base}"
        finally:
            os.close(dirfd)
    raise WorkerRuntimeError(f"Cline 无法建立私有沙箱基目录: {last_error}")


def _sandbox_anchor(path: Path) -> Path:
    """显式覆盖路径的可信根：``path`` 之上最深的已存在真实目录。"""
    anchor = Path(os.path.abspath(str(path)))
    while anchor != anchor.parent:
        try:
            if anchor.is_dir() and not anchor.is_symlink():
                return anchor
        except OSError:
            pass
        anchor = anchor.parent
    raise WorkerRuntimeError(f"Cline 沙箱基目录没有可用的真实目录锚点: {path}")


def resolve_sandbox_layout(
    workspace_root: Path,
    artifact_dir: Path,
    *,
    sandbox_base_dir: Path | None = None,
) -> tuple[Path, Path]:
    """``(claim 级 data_dir, 可信根)``；data_dir 本身尚未创建。"""
    base: Path | None = sandbox_base_dir
    if base is None and os.environ.get(_SANDBOX_DIR_ENV):
        base = Path(os.environ[_SANDBOX_DIR_ENV]).expanduser()
    if base is None:
        base, root = _sandbox_base()
    else:
        root = _sandbox_anchor(base)

    ws_hash = hashlib.sha256(str(workspace_root.resolve()).encode("utf-8")).hexdigest()[:12]
    try:
        rel_claim = artifact_dir.resolve().relative_to(workspace_root.resolve())
    except ValueError:
        rel_claim = Path(artifact_dir.name)
    return Path(os.path.abspath(str(base / ws_hash / rel_claim / SANDBOX_DIR))), root


def resolve_sandbox_data_dir(
    workspace_root: Path,
    artifact_dir: Path,
    *,
    sandbox_base_dir: Path | None = None,
) -> Path:
    """Resolve an isolated host data sandbox directory outside the target repository workspace."""

    return resolve_sandbox_layout(
        workspace_root, artifact_dir, sandbox_base_dir=sandbox_base_dir,
    )[0]


def _mcp_payload(workspace_root: Path) -> dict[str, Any]:
    """Worker 专用 MCP 配置：只暴露 supervisor(worker 角色) 与只读 docs。"""

    cli = shutil.which("bugx") or "bugx"
    return {
        "mcpServers": {
            "bugx-supervisor-worker": {
                "type": "stdio",
                "command": cli,
                "args": [
                    "mcp", "serve", "--root", str(workspace_root), "--role", "worker",
                ],
                "disabled": False,
                "autoApprove": [],
            },
            "bugx-cloud": {
                "type": "stdio",
                "command": cli,
                "args": [
                    "mcp", "docs", "serve", "--root", str(workspace_root),
                    "--db", str(workspace_root / ".bugx" / "knowledge" / "docs.sqlite3"),
                ],
                "disabled": False,
                "autoApprove": [],
            },
        },
    }


def prepare_worker_sandbox(
    workspace_root: Path,
    artifact_dir: Path,
    *,
    source_data_dir: Path | None = None,
    sandbox_base_dir: Path | None = None,
) -> Path:
    """Create the claim-local data dir outside target repo, sync credentials, write worker MCP config."""

    workspace_root = workspace_root.resolve()
    artifact_dir = artifact_dir.resolve()
    if artifact_dir == workspace_root or workspace_root not in artifact_dir.parents:
        raise WorkerRuntimeError(f"Cline artifact_root 越界: {artifact_dir}")

    ensure_workspace_gitignores_bugx(workspace_root)
    clean_legacy_workspace_sandbox(workspace_root)

    data_dir, sandbox_root = resolve_sandbox_layout(
        workspace_root, artifact_dir, sandbox_base_dir=sandbox_base_dir
    )
    settings_dir = data_dir / "settings"
    # D13：整棵沙箱树从可信锚点起逐层 mkdirat/openat(O_NOFOLLOW|O_DIRECTORY)
    # 建立并强制 0700；预建同名符号链接、他人目录、越出锚点一律强失败。
    # 不再保留 mkdir + chmod 的先建后改窗口，也不再做「is_symlink 预检 + mkdir」
    # 这种可被 TOCTOU 绕过的乐观检查。
    try:
        data_fd = open_secure_directory(data_dir, root=sandbox_root, mode=0o700)
        settings_fd = open_secure_directory(settings_dir, root=sandbox_root, mode=0o700)
    except (OSError, AtomicWriteError) as exc:
        raise WorkerRuntimeError(
            f"Cline 无法安全建立 {SANDBOX_DIR} 沙箱目录: {type(exc).__name__}: {exc}"
        ) from exc

    try:
        # 安全同步宿主已认证的 provider、模型与首选项白名单文件，严格禁止软链接
        source_base = (
            source_data_dir
            or (
                Path(os.environ[_SOURCE_DATA_ENV]).expanduser()
                if os.environ.get(_SOURCE_DATA_ENV)
                else None
            )
            or (Path.home() / f".{_NAME}" / "data")
        )
        if source_base.is_dir():
            for rel_path in SANDBOX_SYNC_FILES:
                src_file = source_base / rel_path
                if not src_file.is_file():
                    continue
                dest_parent = data_dir / Path(rel_path).parent
                dest_name = Path(rel_path).name
                try:
                    # 读源：只接受有界的普通文件（解析宿主自己的链接别名，
                    # 但绝不把 FIFO/字符设备当内容拷贝，避免挂死与越权读取）。
                    resolved_source = reject_symlink_components(src_file.resolve())
                    payload = read_regular_file(resolved_source, limit=_SYNC_FILE_MAX_BYTES)
                    # 写目标：在已钉住的私有 dirfd 内原子落盘，固定 0600，
                    # 预建符号链接目标强拒绝，不受 umask 影响。
                    target_fd = (
                        settings_fd if dest_parent == settings_dir
                        else open_secure_directory(dest_parent, root=sandbox_root, mode=0o700)
                    )
                    owns_target_fd = target_fd is not settings_fd
                    try:
                        atomic_write_bytes_at(target_fd, dest_name, payload, mode=0o600)
                    finally:
                        if owns_target_fd:
                            os.close(target_fd)
                except (OSError, AtomicWriteError) as exc:
                    logger.warning("Cline 沙箱凭据同步失败 %s -> %s: %s", src_file, data_dir / rel_path, exc)

        settings_payload = (
            json.dumps(_mcp_payload(workspace_root), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        try:
            atomic_write_bytes_at(settings_fd, MCP_SETTINGS_NAME, settings_payload, mode=0o600)
        except (OSError, AtomicWriteError) as exc:
            raise WorkerRuntimeError(
                f"Cline 无法安全写入 {MCP_SETTINGS_NAME}: {type(exc).__name__}: {exc}"
            ) from exc
    except BaseException:
        os.close(settings_fd)
        os.close(data_fd)
        settings_fd = data_fd = -1
        try:
            remove_secure_directory(data_dir, root=sandbox_root)
        except (OSError, AtomicWriteError):
            pass
        raise
    finally:
        if settings_fd != -1:
            os.close(settings_fd)
        if data_fd != -1:
            os.close(data_fd)
    return data_dir


def resolve_model_and_provider(
    data_dir: Path,
    *,
    requested_model: str | None = None,
    requested_provider: str | None = None,
    excluded_providers: set[str] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve effective (provider, model) for Cline CLI and align sandbox state."""

    settings_dir = data_dir / "settings"
    providers_path = settings_dir / "providers.json"
    models_path = settings_dir / "models.json"

    providers_data: dict[str, Any] = {}
    if providers_path.is_file():
        try:
            providers_data = json.loads(
                read_regular_file(providers_path, limit=_SYNC_FILE_MAX_BYTES).decode("utf-8")
            )
        except (OSError, UnicodeError, ValueError):
            pass

    models_data: dict[str, Any] = {}
    if models_path.is_file():
        try:
            models_data = json.loads(
                read_regular_file(models_path, limit=_SYNC_FILE_MAX_BYTES).decode("utf-8")
            )
        except (OSError, UnicodeError, ValueError):
            pass

    prov_map: dict[str, Any] = providers_data.get("providers", {}) if isinstance(providers_data, dict) else {}

    env_provider = _first_env(_PROVIDER_ENVS) or None
    env_model = _first_env(_MODEL_ENVS) or None

    final_provider = str(requested_provider or "").strip() or env_provider or None
    final_model = str(requested_model or "").strip() or env_model or None

    if not final_provider or not final_model:
        # DOC-243: 使用统一的五级通道阶梯裁决引擎（Free > Subscription > Direct Key > Router > Credits）
        try:
            from core.host_runtime.host_provider_arbitrator import arbitrate_cline_provider
        except ImportError:  # pragma: no cover
            from core.host_provider_arbitrator import arbitrate_cline_provider

        arb_provider, arb_model = arbitrate_cline_provider(
            providers_data,
            models_data,
            requested_provider=final_provider,
            requested_model=final_model,
            excluded_providers=excluded_providers,
            data_dir=data_dir,
        )
        if arb_provider and not final_provider:
            final_provider = arb_provider
        if arb_model and not final_model:
            final_model = arb_model

    # 对齐沙箱内的 providers.json（就地自愈，确保 CLI 参数与沙箱全局状态一致）
    if providers_data and final_provider:
        modified = False
        if providers_data.get("lastUsedProvider") != final_provider:
            providers_data["lastUsedProvider"] = final_provider
            modified = True
        if final_model and final_provider in prov_map and isinstance(prov_map[final_provider], dict):
            st = prov_map[final_provider].setdefault("settings", {})
            if st.get("model") != final_model:
                st["model"] = final_model
                modified = True
        if modified:
            try:
                atomic_write_text(
                    providers_path,
                    json.dumps(providers_data, ensure_ascii=False, indent=2) + "\n",
                    mode=0o600,
                )
            except OSError as exc:
                logger.warning("更新 Cline providers.json 失败: %s", exc)

    return final_provider, final_model


def execute_worker(
    workspace_root: Path,
    claim: Any,
    task_spec: str,
    *,
    supervisor: Any,
    stage_name: str,
    executable: str | None = None,
    model: str | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    """Run one pre-claimed unit in a real, claim-local Cline CLI process."""

    from core.supervisor.worker_runtime import resolve_worker_timeout

    failure = f"{_NAME}_worker_failed"
    ws_root = workspace_root.resolve()
    worker_id = getattr(claim, "worker_id", str(claim))
    execution_id = getattr(claim, "execution_id", f"exec-{worker_id}")
    artifact_root_rel = getattr(claim, "artifact_root", "")
    if not artifact_root_rel:
        raise WorkerRuntimeError(f"{failure}: claim 缺少 artifact_root")
    artifact_dir = (ws_root / artifact_root_rel).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    data_dir = prepare_worker_sandbox(ws_root, artifact_dir)
    eff_provider, eff_model = resolve_model_and_provider(
        data_dir,
        requested_model=model,
        requested_provider=provider,
    )
    providers_file = data_dir / "settings" / "providers.json"
    has_providers_config = providers_file.is_file() and providers_file.stat().st_size > 0
    has_env_credentials = any(bool((os.environ.get(k) or "").strip()) for k in _CREDENTIAL_ENVS)
    if (not has_providers_config or not eff_provider) and not has_env_credentials:
        raise WorkerRuntimeError(
            f"{failure}: 未检测到任何可用的 Cline Provider 配置或凭据 "
            "(缺少 providers.json 且未设置凭据环境变量)"
        )
    # 宿主 profile 预算基数（``worker_timeout_seconds``，导入期 validate_plugin 已
    # 强阻断非正数）：声明了该字段的宿主以它作为 resolve_worker_timeout 的
    # ``base_override``（保留重试退避与 1800s 钳制）；未声明时为 None，与既有
    # tier 阶梯行为逐字节一致（其他宿主零变化）。
    profile_budget = getattr(_PLUGIN.worker_runtime, "worker_timeout_seconds", None)
    base_override = (
        float(profile_budget)
        if isinstance(profile_budget, (int, float))
        and not isinstance(profile_budget, bool)
        and profile_budget > 0
        else None
    )
    timeout_seconds = resolve_worker_timeout(
        model_tier={
            "exploit": "tier_2_exploit",
            "verify": "tier_3_verify",
        }.get(str(stage_name).split("-")[-1], "tier_1_recon"),
        attempt=int(getattr(claim, "attempt", 1) or 1),
        base_override=base_override,
    )
    host_executable = _PLUGIN.identity.executable
    executable = executable or shutil.which(host_executable) or host_executable
    command = [
        executable,
        "--auto-approve", "true",
        "--data-dir", str(data_dir),
        "-c", str(ws_root),
        "--timeout", str(int(math.ceil(timeout_seconds))),
    ]
    if eff_provider:
        command.extend(["-P", eff_provider])
    if eff_model:
        command.extend(["-m", eff_model])
    command.append(task_spec)
    environment = os.environ.copy()
    environment[_DATA_DIR_ENV] = str(data_dir)
    popen_kwargs: dict[str, Any] = {
        "cwd": str(ws_root),
        "env": environment,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "posix":
        popen_kwargs["preexec_fn"] = os.setsid
    elif os.name == "nt":  # pragma: no cover - exercised on Windows hosts
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    process = subprocess.Popen(command, **popen_kwargs)
    try:
        supervisor.start_worker(
            worker_id,
            provider=PROVIDER_KEY,
            execution_id=execution_id,
            process_pid=process.pid,
        )
    except Exception:
        terminate_process_group(process)
        try:
            process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            terminate_process_group(process, force=True)
        raise

    try:
        stdout, stderr = process.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        terminate_process_group(process)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            terminate_process_group(process, force=True)
            stdout, stderr = "", ""
        checkpoint_id = claim_checkpoint_id(supervisor, worker_id, execution_id)
        if checkpoint_id is None:
            raise WorkerRuntimeError(
                f"{failure}: timeout after {timeout_seconds:.1f}s"
            ) from exc
        return {
            "worker_id": worker_id,
            "checkpoint_id": checkpoint_id,
            "status": "checkpointed",
            "exit_code": process.returncode,
            "stdout": (stdout or "")[-2000:],
            "stderr": (stderr or "")[-2000:],
        }

    checkpoint_id = claim_checkpoint_id(supervisor, worker_id, execution_id)
    if checkpoint_id is None:
        detail = (stderr or stdout or "").strip()[-500:]
        raise WorkerRuntimeError(
            f"{failure}: process exited without a valid Checkpoint"
            + (f": {detail}" if detail else "")
        )
    return {
        "worker_id": worker_id,
        "checkpoint_id": checkpoint_id,
        "status": "checkpointed",
        "exit_code": process.returncode,
        "stdout": (stdout or "")[-2000:],
        "stderr": (stderr or "")[-2000:],
    }

