#!/usr/bin/env python3
"""language_battery.py — 按语言分派的编译证据电池。

Python 单元由 ``judge_pipeline`` 的 importlib 电池负责；TypeScript/JavaScript
与 Rust 单元在这里获得 **compile 证据**：每个工具链对项目只跑一次编译/类型
检查（``tsc --noEmit`` / ``cargo check``），结果按诊断归属扇出到每个源文件。

设计约束（2026-12-05 tokcaddy 复盘审计固化）：

- **摊薄编译成本**：单文件单编译不可接受（Rust 每次约 1 分钟），项目级一次
  编译覆盖全部文件；结果按 ``目标指纹 + 配置 + 源文件戳`` 缓存，源码一改
  戳即变、旧结果作废。
- **诚实边界**：只有被编译器真实处理过的文件才记 ``pass``。构建中途失败时
  没轮到的 crate、不属于任何已编译 crate 的散落文件、tsc 有语法错误时被
  整体跳过的语义检查，一律记 ``unknown``，不产出证据。
- **零工作区写入、零联网、零代装依赖**：构建产物落 BugX 全局缓存；cargo
  ``--offline --locked``；工具链或依赖缺失时记 ``blocked`` 并给出原因，绝不
  在受审项目里执行安装。
- **后台执行**：检查作为脱离 collect 进程的后台脚本运行，结果原子落盘；
  collect 只做有界等待（见 judge_phase 的语言编译检查门）。

本文件会被后台脚本直接执行（``python language_battery.py --run <目录>``），
因此模块级不得 import ``core.planning`` 包内其他模块——那会连带执行
``core/planning/__init__.py`` 的全部导入。
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1
COMPILE_EVIDENCE = "compile"

TS_LANGUAGES = frozenset({"javascript", "jsx", "typescript", "tsx"})
COMPILE_FAMILIES = frozenset({"ts", "rust"})

_TSC_TIMEOUT_SECONDS = 600.0
_CARGO_TIMEOUT_SECONDS = 1800.0
_MAX_TSC_CONFIGS = 3
_MAX_CARGO_WORKSPACES = 3
_MAX_LISTED_FILES = 20000
_MAX_MESSAGES_PER_FILE = 6
_MAX_MESSAGE_CHARS = 300
_MAX_JOB_ATTEMPTS = 2
_LOG_READ_BYTES = 4 * 1024 * 1024
_WALK_TTL_SECONDS = 10.0
_STAMP_TTL_SECONDS = 2.0
_PLAN_TTL_SECONDS = 30.0
_METADATA_TTL_SECONDS = 60.0
_SKIP_DIRS = frozenset({
    "node_modules", "target", "dist", "build", "vendor", "__pycache__",
    "venv", ".venv", "coverage",
})
_SOURCE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_PASSTHROUGH_ENV = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN",
)
_CARGO_ARGV_TAIL = ("check", "--workspace", "--message-format=json", "--offline", "--locked")
_CARGO_ENV_KEYS = frozenset({"CARGO_TARGET_DIR", "CARGO_NET_OFFLINE", "CARGO_TERM_COLOR"})
_TSC_ARGV_TAIL = ("--noEmit", "--pretty", "false", "--listFiles")

_TSC_DIAGNOSTIC = re.compile(
    r"^(?P<file>.+?)\((?P<line>\d+),(?P<col>\d+)\): "
    r"(?P<sev>error|warning) (?P<code>TS\d+): (?P<msg>.*)$"
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_lock = threading.Lock()
_walk_cache: dict[tuple[str, str], dict[str, Any]] = {}
_plan_cache: dict[tuple[str, str], tuple[str, float, list["CheckSpec"]]] = {}
_metadata_cache: dict[str, tuple[float, str]] = {}
_result_cache: dict[str, tuple[int, int, dict[str, Any]]] = {}


# ---------------------------------------------------------------------------
# 语言分派
# ---------------------------------------------------------------------------

def source_language(file_path: str) -> str:
    """源文件语言（project_profiler 词表）；非代码文件返回空串。"""
    from core.project_profiler.constants import LANGUAGES_BY_EXT

    name = str(file_path).rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    dot = name.rfind(".")
    return LANGUAGES_BY_EXT.get(name[dot:], "") if dot > 0 else ""


def probe_family(file_path: str) -> str:
    """电池分派族：python / ts / rust / asset（非代码）/ other（无电池的语言）。

    ``python`` 严格按 ``.py`` 判定——importlib 电池的模块名推导只认这个后缀。
    """
    if str(file_path).lower().endswith(".py"):
        return "python"
    language = source_language(file_path)
    if language == "rust":
        return "rust"
    if language in TS_LANGUAGES:
        return "ts"
    return "other" if language else "asset"


def profile_language(file_path: str) -> str:
    """静态画像口径：``python`` / ``asset`` / 其余为语言名。"""
    family = probe_family(file_path)
    if family in ("python", "asset"):
        return family
    return source_language(file_path) or "other"


# ---------------------------------------------------------------------------
# 源文件枚举与源文件戳
# ---------------------------------------------------------------------------

def _walk_language_files(root: Path, family: str) -> tuple[str, ...]:
    from core.project_profiler.constants import LANGUAGES_BY_EXT

    wanted = {"rust"} if family == "rust" else set(TS_LANGUAGES)
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS
        )
        for name in filenames:
            dot = name.rfind(".")
            if dot > 0 and LANGUAGES_BY_EXT.get(name[dot:].lower()) in wanted:
                found.append(
                    os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
                )
                if len(found) >= _MAX_LISTED_FILES:
                    return tuple(sorted(found))
    return tuple(sorted(found))


def _source_stamp(root: Path, files: Iterable[str]) -> str:
    digest = hashlib.sha256()
    for rel in files:
        try:
            stat = os.stat(os.path.join(root, rel))
            digest.update(f"{rel}|{stat.st_size}|{stat.st_mtime_ns}\n".encode())
        except OSError:
            digest.update(f"{rel}|missing\n".encode())
    return digest.hexdigest()[:32]


def _language_snapshot(root: Path, family: str) -> tuple[tuple[str, ...], str]:
    """(文件列表, 源文件戳)。文件列表复用 10s；文件戳最多复用 2s。"""
    key = (str(root), family)
    now = time.time()
    with _lock:
        entry = _walk_cache.get(key)
        if entry is not None and now - entry["stamped_at"] < _STAMP_TTL_SECONDS:
            return entry["files"], entry["stamp"]
    needs_walk = entry is None or now - entry["walked_at"] >= _WALK_TTL_SECONDS
    walked_at = now if needs_walk else entry["walked_at"]
    files = _walk_language_files(root, family) if needs_walk else entry["files"]
    stamp = _source_stamp(root, files)
    with _lock:
        _walk_cache[key] = {
            "walked_at": walked_at, "stamped_at": now, "files": files, "stamp": stamp,
        }
    return files, stamp


def language_files(root: Path, family: str) -> tuple[str, ...]:
    """项目内某语言族的全部源文件（根相对 posix 路径，已排序）。"""
    return _language_snapshot(Path(root).resolve(), family)[0]


# ---------------------------------------------------------------------------
# 工具链探测与检查规格
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CheckSpec:
    toolchain: str
    family: str
    label: str
    cwd: Path
    argv: tuple[str, ...]
    display: str
    env: tuple[tuple[str, str], ...]
    timeout_seconds: float
    blocked: str = ""

    @property
    def spec_id(self) -> str:
        return "|".join((self.toolchain, self.label, " ".join(self.argv), str(self.cwd)))


def _blocked(root: Path, family: str, toolchain: str, reason: str) -> CheckSpec:
    return CheckSpec(
        toolchain, family, "(blocked)", root, (), reason, (), 0.0, blocked=reason,
    )


def _tsc_command(root: Path) -> tuple[str, ...] | None:
    """项目本地 typescript 优先（不联网、不代装），其次 PATH 上的 tsc。"""
    local_bin = root / "node_modules" / ".bin" / "tsc"
    local_js = root / "node_modules" / "typescript" / "bin" / "tsc"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return (str(local_bin),)
    if local_js.is_file():
        node = shutil.which("node")
        return (node, str(local_js)) if node else None
    on_path = shutil.which("tsc")
    return (on_path,) if on_path else None


def _tsc_specs(root: Path) -> list[CheckSpec]:
    configs = sorted(p for p in root.glob("tsconfig*.json") if p.is_file())
    if not configs:
        return [_blocked(root, "ts", "tsc", "未找到 tsconfig*.json")]
    if not shutil.which("node"):
        return [_blocked(root, "ts", "tsc", "PATH 上找不到 node（BugX 不代装工具链）")]
    prefix = _tsc_command(root)
    if prefix is None:
        return [_blocked(
            root, "ts", "tsc",
            "项目未安装 typescript 且 PATH 上无 tsc（BugX 不代装依赖）",
        )]
    return [
        CheckSpec(
            "tsc", "ts", cfg.name, root,
            (*prefix, *_TSC_ARGV_TAIL, "-p", str(cfg)),
            f"tsc --noEmit --listFiles -p {cfg.name}",
            (), _TSC_TIMEOUT_SECONDS,
        )
        for cfg in configs[:_MAX_TSC_CONFIGS]
    ]


def _cargo_target_base(root: Path) -> Path:
    from core import bugx_paths

    project_key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    return bugx_paths.global_cache_root() / "lang-check" / "cargo-target" / project_key


def _job_env(extra: Iterable[tuple[str, str]] = ()) -> dict[str, str]:
    """最小环境：只透传工具链必需项，API Key/Token 一律不进子进程。"""
    env = {name: os.environ[name] for name in _PASSTHROUGH_ENV if os.environ.get(name)}
    env.update(dict(extra))
    env.setdefault("PATH", os.defpath)
    return env


def _nearest_manifest(root: Path, rel: str) -> Path | None:
    current = (root / rel).parent
    while True:
        if (current / "Cargo.toml").is_file():
            return current
        if current == root:
            return None
        current = current.parent


def _workspace_root(cargo: str, manifest_dir: Path) -> Path:
    key = str(manifest_dir)
    now = time.time()
    with _lock:
        hit = _metadata_cache.get(key)
    if hit and now - hit[0] < _METADATA_TTL_SECONDS:
        return Path(hit[1])
    resolved = manifest_dir
    try:
        proc = subprocess.run(
            [cargo, "metadata", "--no-deps", "--format-version", "1", "--offline"],
            cwd=str(manifest_dir), env=_job_env((("CARGO_NET_OFFLINE", "true"),)),
            capture_output=True, text=True, timeout=30, check=False,
        )
        if proc.returncode == 0:
            value = json.loads(proc.stdout).get("workspace_root")
            if value:
                resolved = Path(value)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    with _lock:
        _metadata_cache[key] = (now, str(resolved))
    return resolved


def _cargo_specs(root: Path) -> list[CheckSpec]:
    cargo = shutil.which("cargo")
    if not cargo:
        return [_blocked(root, "rust", "cargo", "PATH 上找不到 cargo（BugX 不代装工具链）")]
    manifests = sorted({
        found for found in (
            _nearest_manifest(root, rel) for rel in language_files(root, "rust")
        ) if found is not None
    })
    if not manifests:
        return [_blocked(
            root, "rust", "cargo", "Rust 文件不属于任何 Cargo package（向上找不到 Cargo.toml）",
        )]
    groups: dict[Path, None] = {}
    for manifest in manifests:
        groups.setdefault(_workspace_root(cargo, manifest))
    specs: list[CheckSpec] = []
    for workspace in sorted(groups)[:_MAX_CARGO_WORKSPACES]:
        relative = os.path.relpath(workspace, root)
        label = relative.replace(os.sep, "/") if not relative.startswith("..") else workspace.name
        workspace_key = hashlib.sha256(str(workspace).encode()).hexdigest()[:12]
        specs.append(CheckSpec(
            "cargo", "rust", label, workspace, (cargo, *_CARGO_ARGV_TAIL),
            "cargo check --workspace --message-format=json --offline --locked",
            (
                ("CARGO_TARGET_DIR", str(_cargo_target_base(root) / workspace_key)),
                ("CARGO_NET_OFFLINE", "true"),
                ("CARGO_TERM_COLOR", "never"),
            ),
            _CARGO_TIMEOUT_SECONDS,
        ))
    return specs


def build_specs(root: Path, family: str) -> list[CheckSpec]:
    root = Path(root).resolve()
    return _tsc_specs(root) if family == "ts" else _cargo_specs(root)


def _specs(root: Path, family: str, stamp: str) -> list[CheckSpec]:
    key = (str(root), family)
    now = time.time()
    with _lock:
        hit = _plan_cache.get(key)
    if hit and hit[0] == stamp and now - hit[1] < _PLAN_TTL_SECONDS:
        return hit[2]
    specs = build_specs(root, family)
    with _lock:
        _plan_cache[key] = (stamp, now, specs)
    return specs


# ---------------------------------------------------------------------------
# 检查状态：结果缓存 + 后台任务
# ---------------------------------------------------------------------------

def store_root(root: Path) -> Path:
    return Path(root).resolve() / ".bugx" / "state" / "lang-check"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def _load_result(store: Path) -> dict[str, Any] | None:
    path = store / "result.json"
    try:
        stat = os.stat(path)
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None
    with _lock:
        hit = _result_cache.get(str(path))
    if hit and hit[0] == signature[0] and hit[1] == signature[1]:
        return hit[2]
    result = _read_json(path)
    if result is not None:
        _result_cache[str(path)] = (signature[0], signature[1], result)
    return result


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _engine_root() -> Path:
    return Path(__file__).resolve().parents[2]


@dataclass
class CheckState:
    spec: CheckSpec
    key: str
    store: Path
    state: str  # done | running | pending | died | blocked
    result: dict[str, Any] | None = None
    detail: str = ""

    def refresh(self) -> None:
        if self.state != "running":
            return
        result = _load_result(self.store)
        if result is not None:
            self.state, self.result, self.detail = "done", result, ""
            return
        job = _read_json(self.store / "job.json") or {}
        pid = job.get("pid")
        if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
            elapsed = max(0, int(time.time() - float(job.get("started_at") or time.time())))
            self.detail = f"{self.spec.display}（已运行 {elapsed}s）"
            return
        self.state = "died"
        self.detail = f"{self.spec.display} 后台任务已退出但未产出结果"


def _classify(spec: CheckSpec, key: str, store: Path) -> CheckState:
    result = _load_result(store)
    if result is not None:
        return CheckState(spec, key, store, "done", result)
    job = _read_json(store / "job.json") or {}
    pid = job.get("pid")
    if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
        elapsed = max(0, int(time.time() - float(job.get("started_at") or time.time())))
        return CheckState(spec, key, store, "running", None, f"{spec.display}（已运行 {elapsed}s）")
    attempts = int(job.get("attempts") or 0)
    if attempts >= _MAX_JOB_ATTEMPTS:
        return CheckState(
            spec, key, store, "died", None,
            f"{spec.display} 后台检查 {attempts} 次均未产出结果",
        )
    return CheckState(spec, key, store, "pending", None, spec.display)


def _spec_to_json(spec: CheckSpec) -> dict[str, Any]:
    return {
        "toolchain": spec.toolchain, "family": spec.family, "label": spec.label,
        "cwd": str(spec.cwd), "argv": list(spec.argv), "display": spec.display,
        "env": [list(pair) for pair in spec.env],
        "timeout_seconds": spec.timeout_seconds, "blocked": spec.blocked,
    }


def _spawn(state: CheckState, root: Path) -> CheckState:
    store = state.store
    job = _read_json(store / "job.json") or {}
    record: dict[str, Any] = {
        "pid": None, "started_at": time.time(),
        "attempts": int(job.get("attempts") or 0) + 1,
        "display": state.spec.display,
    }
    try:
        _write_json(store / "spec.json", {
            "schema_version": SCHEMA_VERSION, "key": state.key,
            "root": str(root), "spec": _spec_to_json(state.spec),
        })
        proc = subprocess.Popen(
            [
                sys.executable,
                str(_engine_root() / "core" / "planning" / "language_battery.py"),
                "--run", str(store),
            ],
            cwd=str(_engine_root()),
            env=_job_env((("PYTHONPATH", str(_engine_root())),)),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
        record["pid"] = proc.pid
        state = CheckState(
            state.spec, state.key, store, "running", None,
            f"{state.spec.display}（后台检查已启动）",
        )
    except (OSError, ValueError, RuntimeError) as exc:
        state = CheckState(
            state.spec, state.key, store, "died", None,
            f"{state.spec.display} 后台检查无法启动：{str(exc)[:120]}",
        )
        record["spawn_error"] = str(exc)[:200]
    try:
        _write_json(store / "job.json", record)
    except (OSError, ValueError, RuntimeError):
        pass
    return state


def plan_family(root: Path, family: str, fingerprint: str, *, spawn: bool = False) -> list[CheckState]:
    """某语言族全部检查的当前状态。``spawn=True`` 时为尚未运行的检查拉起后台任务。"""
    root = Path(root).resolve()
    _files, stamp = _language_snapshot(root, family)
    states: list[CheckState] = []
    for spec in _specs(root, family, stamp):
        if spec.blocked:
            states.append(CheckState(spec, "", store_root(root) / family, "blocked", None, spec.blocked))
            continue
        key = hashlib.sha256(f"{fingerprint}|{spec.spec_id}|{stamp}".encode()).hexdigest()[:16]
        state = _classify(spec, key, store_root(root) / family / key)
        if state.state == "pending" and spawn:
            state = _spawn(state, root)
        states.append(state)
    return states


def ensure_checks(root: Path, files: Iterable[str], fingerprint: str) -> list[CheckState]:
    """按涉及的源文件拉起（或复用）各语言族的后台检查，返回其当前状态。"""
    families = sorted({probe_family(f) for f in files} & COMPILE_FAMILIES)
    states: list[CheckState] = []
    for family in families:
        states.extend(plan_family(root, family, fingerprint, spawn=True))
    return states


def wait_for_checks(states: list[CheckState], timeout: float) -> bool:
    """有界等待：最多 ``timeout`` 秒，每秒刷新；返回是否全部到达终态。"""
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        if not any(state.state == "running" for state in states):
            return True
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        time.sleep(min(1.0, remaining))
        for state in states:
            state.refresh()


# ---------------------------------------------------------------------------
# 诊断归属 → 每文件状态
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FileStatus:
    status: str  # pass | failed
    rel: str
    toolchain: str
    display: str
    errors: int
    warnings: int
    messages: tuple[str, ...]


def _to_status(state: CheckState, rel: str, entry: Mapping[str, Any], status: str) -> FileStatus:
    return FileStatus(
        status, rel, state.spec.toolchain, state.spec.display,
        int(entry.get("errors") or 0), int(entry.get("warnings") or 0),
        tuple(str(m) for m in (entry.get("messages") or ())),
    )


def _relative(file_path: str) -> str | None:
    rel = posixpath.normpath(str(file_path).replace(os.sep, "/"))
    if rel.startswith("..") or rel.startswith("/") or rel == ".":
        return None
    return rel


def file_status(states: list[CheckState], file_path: str) -> FileStatus | None:
    """合并同族各检查：任一 failed 即 failed；否则须有明确 pass；都不涉及 → None。

    None 表示没有任何编译器真实处理过该文件，调用方不得据此产出证据。
    """
    rel = _relative(file_path)
    if rel is None:
        return None
    failed: FileStatus | None = None
    passed: FileStatus | None = None
    for state in states:
        entry = ((state.result or {}).get("files") or {}).get(rel)
        if not isinstance(entry, Mapping):
            continue
        if entry.get("status") == "failed" and failed is None:
            failed = _to_status(state, rel, entry, "failed")
        elif entry.get("status") == "pass" and passed is None:
            passed = _to_status(state, rel, entry, "pass")
    return failed or passed


def _job_refs(states: list[CheckState]) -> list[dict[str, Any]]:
    refs = []
    for state in states:
        result = state.result or {}
        if not result:
            continue
        refs.append({
            "display": state.spec.display,
            "key": state.key,
            "status": result.get("status"),
            "exit_code": result.get("exit_code"),
            "started_at": result.get("started_at"),
            "finished_at": result.get("finished_at"),
            "duration_ms": result.get("duration_ms"),
            "tool_version": result.get("tool_version"),
            "stdout_sha256": result.get("stdout_sha256"),
            "stderr_sha256": result.get("stderr_sha256"),
        })
    return refs


# ---------------------------------------------------------------------------
# compile 证据落盘（形状与 judge_pipeline.run_battery 的条目一致）
# ---------------------------------------------------------------------------

def _emit(
    *, root: Path, artifact_root: Path, unit_id: str, desc: str, command: str,
    argv: tuple[str, ...], exit_code: int, stdout: str, stderr: str,
    duration_ms: float, jobs: list[dict[str, Any]], lease_id: str,
    execution_id: str, worker_id: str, run_id: str, round_no: int,
    target_fingerprint: str,
) -> dict[str, Any]:
    artifact_root = Path(artifact_root)
    artifact_root.mkdir(parents=True, exist_ok=True)
    passed = exit_code == 0
    status = "passed" if passed else "error"
    record = {
        "schema_version": 2, "argv": list(argv), "command": command, "desc": desc,
        "evidence_kind": COMPILE_EVIDENCE, "exit_code": exit_code,
        "stdout": stdout[:2000], "stderr": stderr[-2000:],
        "duration_ms": duration_ms, "execution_id": execution_id,
        "lease_id": lease_id, "worker_id": worker_id, "run_id": run_id,
        "round_no": round_no, "unit_id": unit_id,
        "status": "success" if passed else "error", "timestamp": time.time(),
        "target_fingerprint": target_fingerprint,
        "compile_check": {"jobs": jobs},
    }
    name = f"probe-{hashlib.sha256((unit_id + chr(0) + desc).encode()).hexdigest()[:32]}.json"
    path = artifact_root / name
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(path, 0o600)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        relative = os.path.relpath(path.resolve(), root).replace(os.sep, "/")
    receipt = {
        "schema_version": 1, "execution_id": execution_id, "worker_id": worker_id,
        "lease_id": lease_id, "command": command, "exit_code": exit_code,
        "artifact_path": relative, "artifact_sha256": sha, "status": status,
    }
    return {
        "_unit_id": unit_id, "evidence_kind": COMPILE_EVIDENCE,
        "command": command, "exit_code": exit_code,
        "artifact_path": relative, "artifact_sha256": sha,
        "target_fingerprint": target_fingerprint, "timestamp": record["timestamp"],
        "worker_id": worker_id, "run_id": run_id, "round_no": round_no,
        "lease_id": lease_id, "status": status,
        "execution_receipt": receipt,
        "_stdout_excerpt": stdout[:900], "_stderr_excerpt": stderr[-900:],
    }


def _states_for_files(root: Path, files: Iterable[str], fingerprint: str) -> list[CheckState]:
    grouped: dict[str, list[CheckState]] = {}
    for file in files:
        family = probe_family(file)
        if family in COMPILE_FAMILIES and family not in grouped:
            grouped[family] = plan_family(root, family, fingerprint)
    return [state for group in grouped.values() for state in group]


def _first_argv(states: list[CheckState]) -> tuple[str, ...]:
    return next((tuple(state.spec.argv) for state in states if state.result), ())


def _job_duration(jobs: list[dict[str, Any]]) -> float:
    return max((float(job.get("duration_ms") or 0) for job in jobs), default=0.0)


def compile_evidence_for(
    *, root: Path, unit_id: str, file_path: str, artifact_root: Path,
    lease_id: str, execution_id: str, worker_id: str, run_id: str,
    target_fingerprint: str, round_no: int = 1,
) -> dict[str, Any] | None:
    """单个源文件的 compile 证据；文件未被编译器真实处理过时返回 None。"""
    family = probe_family(file_path)
    rel = _relative(file_path)
    if family not in COMPILE_FAMILIES or rel is None:
        return None
    root = Path(root).resolve()
    states = plan_family(root, family, target_fingerprint)
    status = file_status(states, rel)
    if status is None:
        return None
    jobs = _job_refs(states)
    return _emit(
        root=root, artifact_root=artifact_root, unit_id=unit_id,
        desc=f"compile-check[{status.toolchain}] {status.rel}",
        command=f"{status.display} <compile-check:{status.toolchain} {status.rel}>",
        argv=_first_argv(states), exit_code=0 if status.status == "pass" else 1,
        stdout=(
            f"compile_check={status.status} errors={status.errors} "
            f"warnings={status.warnings} tool={status.toolchain}"
        ),
        stderr="\n".join(status.messages), duration_ms=_job_duration(jobs), jobs=jobs,
        lease_id=lease_id, execution_id=execution_id, worker_id=worker_id,
        run_id=run_id, round_no=round_no, target_fingerprint=target_fingerprint,
    )


def flow_compile_ready(
    root: Path, participant_files: Iterable[str], fingerprint: str,
) -> tuple[bool, str]:
    """业务链路编译冒烟的前置条件：每个编译类参与文件都有 pass 的编译证据。"""
    files = list(participant_files)
    states = _states_for_files(Path(root).resolve(), files, fingerprint)
    missing: list[str] = []
    for file in files:
        if probe_family(file) not in COMPILE_FAMILIES:
            missing.append(f"{file}（无编译电池）")
            continue
        status = file_status(states, file)
        if status is None or status.status != "pass":
            missing.append(f"{file}（{status.status if status else 'unknown'}）")
    return (not missing), "、".join(missing[:5])


def flow_compile_evidence(
    *, root: Path, unit_id: str, participant_files: list[str], artifact_root: Path,
    lease_id: str, execution_id: str, worker_id: str, run_id: str,
    target_fingerprint: str, round_no: int = 1,
) -> dict[str, Any] | None:
    """业务链路的编译冒烟证据：参与文件全部有 pass 的编译证据才产出。"""
    ready, _reason = flow_compile_ready(root, participant_files, target_fingerprint)
    if not ready:
        return None
    root = Path(root).resolve()
    states = [
        state for state in _states_for_files(root, participant_files, target_fingerprint)
        if state.result
    ]
    jobs = _job_refs(states)
    display = ", ".join(dict.fromkeys(job["display"] for job in jobs)) or "compile-check"
    return _emit(
        root=root, artifact_root=artifact_root, unit_id=unit_id,
        desc=f"flow-compile-smoke {unit_id}",
        command=f"{display} <flow-compile-smoke {unit_id} participants={len(participant_files)}>",
        argv=_first_argv(states), exit_code=0,
        stdout=f"flow_compile_ok participants={len(participant_files)}",
        stderr="\n".join(participant_files),
        duration_ms=_job_duration(jobs), jobs=jobs,
        lease_id=lease_id, execution_id=execution_id, worker_id=worker_id,
        run_id=run_id, round_no=round_no, target_fingerprint=target_fingerprint,
    )


# ---------------------------------------------------------------------------
# 后台任务：执行一次项目级检查并落盘结果
# ---------------------------------------------------------------------------

def _rel_path(root: Path, cwd: Path, raw: str) -> str | None:
    text = raw.strip().strip('"')
    if not text:
        return None
    absolute = text if os.path.isabs(text) else os.path.join(cwd, text)
    try:
        relative = os.path.relpath(os.path.realpath(absolute), os.path.realpath(root))
    except ValueError:
        return None
    if relative == ".." or relative.startswith(".." + os.sep):
        return None
    return relative.replace(os.sep, "/")


def _clip(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()[:_MAX_MESSAGE_CHARS]


def _parse_tsc(root: Path, cwd: Path, stdout: str) -> tuple[dict[str, dict[str, Any]], set[str], bool]:
    """→ (每文件诊断, 程序包含的文件, 是否存在语法级错误)。"""
    diags: dict[str, dict[str, Any]] = {}
    listed: set[str] = set()
    syntax_error = False
    in_list = False
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _TSC_DIAGNOSTIC.match(line)
        if match:
            rel = _rel_path(root, cwd, match.group("file"))
            if rel is None:
                continue
            entry = diags.setdefault(rel, {"errors": 0, "warnings": 0, "messages": []})
            if match.group("sev") == "error":
                entry["errors"] += 1
                if match.group("code").startswith("TS1"):
                    syntax_error = True
            else:
                entry["warnings"] += 1
            if len(entry["messages"]) < _MAX_MESSAGES_PER_FILE:
                entry["messages"].append(_clip(
                    f"{match.group('line')}:{match.group('col')} {match.group('code')}: "
                    f"{match.group('msg')}"
                ))
            continue
        if line.startswith("List of files"):
            in_list = True
            continue
        if in_list or (os.path.isabs(line) and line.endswith(_SOURCE_SUFFIXES)):
            rel = _rel_path(root, cwd, line)
            if rel is not None and rel.endswith(_SOURCE_SUFFIXES):
                listed.add(rel)
    return diags, listed, syntax_error


def _parse_cargo(
    root: Path, cwd: Path, stdout: str,
) -> tuple[dict[str, dict[str, Any]], set[str], bool | None]:
    """→ (每文件诊断, 已产出编译产物的 crate 源目录, build-finished 成功标志)。"""
    diags: dict[str, dict[str, Any]] = {}
    checked: set[str] = set()
    success: bool | None = None
    for raw in stdout.splitlines():
        if not raw.startswith("{"):
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        reason = message.get("reason")
        if reason == "compiler-message":
            compiler = message.get("message") or {}
            level = compiler.get("level")
            if level not in ("error", "warning"):
                continue
            spans = [s for s in (compiler.get("spans") or []) if isinstance(s, dict)]
            primary = [s for s in spans if s.get("is_primary")] or spans[:1]
            title = _ANSI_ESCAPE.sub("", str(compiler.get("rendered") or compiler.get("message") or ""))
            lines = title.splitlines()
            title = _clip(lines[0] if lines else "")
            for span in primary:
                rel = _rel_path(root, cwd, str(span.get("file_name") or ""))
                if rel is None:
                    continue
                entry = diags.setdefault(rel, {"errors": 0, "warnings": 0, "messages": []})
                if level == "error":
                    entry["errors"] += 1
                else:
                    entry["warnings"] += 1
                if len(entry["messages"]) < _MAX_MESSAGES_PER_FILE:
                    entry["messages"].append(f"{span.get('line_start', '?')}:{title}")
        elif reason == "compiler-artifact":
            src = str(((message.get("target") or {}).get("src_path")) or "")
            if src:
                absolute = src if os.path.isabs(src) else os.path.join(cwd, src)
                checked.add(os.path.realpath(os.path.dirname(absolute)))
        elif reason == "build-finished":
            success = bool(message.get("success"))
    return diags, checked, success


def _unknown_files(root: Path, family: str) -> dict[str, dict[str, Any]]:
    return {
        rel: {"status": "unknown", "errors": 0, "warnings": 0, "messages": []}
        for rel in language_files(root, family)
    }


def _tail(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return " | ".join(lines[-2:])[-_MAX_MESSAGE_CHARS:]


def _tsc_list_only(spec: CheckSpec, env: dict[str, str]) -> set[str]:
    """首跑带 --listFiles 仍拿不到程序文件清单时，单独取一次清单（不做类型检查）。"""
    if "-p" not in spec.argv:
        return set()
    cut = spec.argv.index("-p")
    argv = [a for a in spec.argv[:cut] if a not in ("--noEmit", "--listFiles")]
    argv.append("--listFilesOnly")
    try:
        proc = subprocess.run(
            [*argv, "-p", spec.argv[cut + 1]], cwd=str(spec.cwd), env=env,
            capture_output=True, text=True, timeout=300, check=False,
        )
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return set()
    return _parse_tsc(Path(spec.cwd).resolve(), spec.cwd, proc.stdout or "")[1]


def _is_under(absolute: str, directory: str) -> bool:
    try:
        return os.path.commonpath([absolute, directory]) == directory
    except ValueError:
        return False


def _evaluate(
    spec: CheckSpec, root: Path, stdout: str, stderr: str, exit_code: int | None,
    timed_out: bool, env: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], str, str]:
    """把一次检查的原始输出折算成每文件状态与总体状态（诚实边界的唯一实现处）。"""
    root = Path(root).resolve()
    if timed_out:
        return _unknown_files(root, spec.family), "timeout", (
            f"超过 {int(spec.timeout_seconds)}s 被终止"
        )
    if spec.toolchain == "tsc":
        diags, listed, syntax_error = _parse_tsc(root, spec.cwd, stdout)
        if not listed and exit_code != 0:
            listed = _tsc_list_only(spec, env)
        files: dict[str, dict[str, Any]] = {}
        for rel in language_files(root, "ts"):
            entry = diags.get(rel, {"errors": 0, "warnings": 0, "messages": []})
            if entry["errors"]:
                status = "failed"
            elif rel in listed and not syntax_error:
                # tsc 只在零语法错误时才做语义检查：有语法错误时无诊断 ≠ 通过。
                status = "pass"
            else:
                status = "unknown"
            files[rel] = {**entry, "status": status}
        if exit_code == 0:
            return files, "ok", ""
        if diags:
            return files, "failed", _tail(stderr)
        return files, "blocked", _tail(stderr) or "tsc 异常退出且没有任何诊断"
    diags, checked, success = _parse_cargo(root, spec.cwd, stdout)
    files = {}
    for rel in language_files(root, "rust"):
        entry = diags.get(rel, {"errors": 0, "warnings": 0, "messages": []})
        absolute = os.path.realpath(os.path.join(root, rel))
        if entry["errors"]:
            status = "failed"
        elif any(_is_under(absolute, directory) for directory in checked):
            # 只有落在「已产出编译产物」的 crate 源目录下的文件才算被处理过；
            # 构建中途失败时没轮到的 crate、不属于任何 crate 的散落文件都记未知。
            status = "pass"
        else:
            status = "unknown"
        files[rel] = {**entry, "status": status}
    if exit_code == 0 or success is True:
        return files, "ok", ""
    if success is False:
        return files, "failed", ""
    return files, "blocked", _tail(stderr) or "cargo 未进入编译阶段"


def _spec_from_json(data: Mapping[str, Any]) -> CheckSpec:
    return CheckSpec(
        str(data.get("toolchain") or ""), str(data.get("family") or ""),
        str(data.get("label") or ""), Path(str(data.get("cwd") or "")),
        tuple(str(a) for a in (data.get("argv") or [])),
        str(data.get("display") or ""),
        tuple((str(k), str(v)) for k, v in (data.get("env") or [])),
        float(data.get("timeout_seconds") or 0),
        str(data.get("blocked") or ""),
    )


def _same_file(left: str, right: str | None) -> bool:
    if not right or not left:
        return False
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _validate_spec(spec: CheckSpec, root: Path) -> str:
    """执行前复核 spec。结果目录位于受审项目内，spec.json 可能被项目内容改写，
    这里只放行引擎自己会生成的命令形态，防止被改写成任意命令后以审计者权限执行。"""
    if spec.blocked or not (0 < spec.timeout_seconds <= 3600) or len(spec.argv) < 4:
        return "spec 缺少可执行内容或命令不完整"
    project = str(root)
    if spec.toolchain == "cargo":
        if tuple(spec.argv[1:]) != _CARGO_ARGV_TAIL or not _same_file(spec.argv[0], shutil.which("cargo")):
            return "cargo 命令形态不在白名单"
        if not _is_under(os.path.realpath(spec.cwd), project) or not (spec.cwd / "Cargo.toml").is_file():
            return "cargo 工作目录越出项目根"
        env = dict(spec.env)
        if set(env) - _CARGO_ENV_KEYS or env.get("CARGO_NET_OFFLINE") != "true":
            return "cargo 环境变量不在白名单"
        target = env.get("CARGO_TARGET_DIR") or ""
        if not _is_under(os.path.realpath(target), os.path.realpath(_cargo_target_base(root))):
            return "CARGO_TARGET_DIR 不在 BugX 缓存目录内"
        return ""
    if spec.toolchain == "tsc":
        prefix_len = 2 if os.path.basename(spec.argv[0]).startswith("node") else 1
        if tuple(spec.argv[prefix_len:-2]) != _TSC_ARGV_TAIL or spec.argv[-2] != "-p":
            return "tsc 命令形态不在白名单"
        config = Path(spec.argv[-1])
        if not config.name.startswith("tsconfig") or not _is_under(os.path.realpath(config), project):
            return "tsc 配置文件越出项目根"
        if prefix_len == 2:
            if not _same_file(spec.argv[0], shutil.which("node")) or not _is_under(os.path.realpath(spec.argv[1]), project):
                return "tsc 运行器不在白名单"
        elif not _same_file(spec.argv[0], shutil.which("tsc")) and not _is_under(os.path.realpath(spec.argv[0]), project):
            return "tsc 可执行文件不在白名单"
        if spec.env:
            return "tsc 不应携带环境变量"
        return ""
    return "未知工具链"


def _tool_version(spec: CheckSpec, env: dict[str, str]) -> str:
    try:
        if spec.toolchain == "cargo":
            rustc = shutil.which("rustc")
            argv = [rustc, "--version"] if rustc else [spec.argv[0], "--version"]
        else:
            prefix_len = 2 if os.path.basename(spec.argv[0]).startswith("node") else 1
            argv = list(spec.argv[:prefix_len]) + ["--version"]
        proc = subprocess.run(
            argv, cwd=str(spec.cwd), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30, check=False,
        )
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return ""
    text = (proc.stdout or proc.stderr).strip()
    return text.splitlines()[0][:120] if text else ""


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        from core.infra.process_tree import terminate_process_tree

        terminate_process_tree(getattr(proc, "pid", None), proc=proc, grace_seconds=0.2)
    except ImportError:
        try:
            proc.kill()
        except OSError:
            pass


def _read_log(path: Path) -> tuple[str, str]:
    """→ (前 4MB 文本, 全文件 sha256)。"""
    digest = hashlib.sha256()
    head = b""
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                if len(head) < _LOG_READ_BYTES:
                    head += chunk[: _LOG_READ_BYTES - len(head)]
    except OSError:
        return "", ""
    return head.decode("utf-8", errors="replace"), digest.hexdigest()


def _write_result(
    store: Path, *, spec: CheckSpec, status: str, detail: str, started: float,
    exit_code: int | None = None, files: dict[str, dict[str, Any]] | None = None,
    tool_version: str = "", stdout_sha: str = "", stderr_sha: str = "",
) -> None:
    files = files or {}
    summary = {"pass": 0, "failed": 0, "unknown": 0}
    for entry in files.values():
        key = str(entry.get("status"))
        summary[key] = summary.get(key, 0) + 1
    _write_json(store / "result.json", {
        "schema_version": SCHEMA_VERSION, "status": status, "detail": detail,
        "toolchain": spec.toolchain, "family": spec.family, "label": spec.label,
        "display": spec.display, "argv": list(spec.argv), "cwd": str(spec.cwd),
        "started_at": started, "finished_at": time.time(),
        "duration_ms": round((time.time() - started) * 1000, 2),
        "exit_code": exit_code, "tool_version": tool_version, "files": files,
        "summary": summary, "stdout_sha256": stdout_sha, "stderr_sha256": stderr_sha,
    })


def run_job(store: Path) -> int:
    """后台任务入口：执行 spec 描述的一次项目级检查，原子落盘 result.json。"""
    store = Path(store).absolute()
    payload = _read_json(store / "spec.json") or {}
    spec = _spec_from_json(payload.get("spec") or {})
    started = time.time()
    root_text = str(payload.get("root") or "")
    root = Path(root_text) if root_text else None
    problem = ""
    if root is None:
        problem = "spec 缺少项目根"
    else:
        # 检查目录固定为 <项目根>/.bugx/state/lang-check/<语言族>/<键>
        parents = store.parents
        if len(parents) < 5 or parents[4] != root:
            problem = "检查目录不在声明的项目根内"
        else:
            problem = _validate_spec(spec, root)
    if problem:
        _write_result(store, spec=spec, status="died", detail=f"spec 校验失败：{problem}", started=started)
        return 1
    env = _job_env(spec.env)
    out_path, err_path = store / "stdout.log", store / "stderr.log"
    exit_code: int | None = None
    timed_out = False
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proc = subprocess.Popen(
                list(spec.argv), cwd=str(spec.cwd), env=env,
                stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                start_new_session=True, close_fds=True,
            )
            try:
                exit_code = proc.wait(timeout=spec.timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc)
                try:
                    exit_code = proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    pass
    except OSError as exc:
        _write_result(
            store, spec=spec, status="died", detail=f"无法启动检查：{str(exc)[:160]}",
            started=started,
        )
        return 1
    stdout, stdout_sha = _read_log(out_path)
    stderr, stderr_sha = _read_log(err_path)
    files, status, detail = _evaluate(spec, root, stdout, stderr, exit_code, timed_out, env)
    _write_result(
        store, spec=spec, status=status, detail=detail, started=started,
        exit_code=exit_code, files=files, tool_version=_tool_version(spec, env),
        stdout_sha=stdout_sha, stderr_sha=stderr_sha,
    )
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--run":
        return run_job(Path(argv[1]))
    print("用法：python language_battery.py --run <检查目录>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        _code = main(sys.argv[1:])
    except Exception:  # noqa: BLE001 - 后台无终端，异常必须落盘否则无从复盘
        if len(sys.argv) == 3 and sys.argv[1] == "--run":
            try:
                (Path(sys.argv[2]) / "runner-error.txt").write_text(
                    traceback.format_exc(), encoding="utf-8",
                )
            except OSError:
                pass
        _code = 1
    raise SystemExit(_code)
