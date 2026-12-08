#!/usr/bin/env python3
"""Worker 黑盒复合工具 `bugx_blackbox_run`。

一个结构化入口覆盖探索/断言/流量/用例/校验/模糊/差分/最小化。执行本身
委托 `run_sandboxed_probe`：等价于「已 worker_start 的 claim + argv-only +
60s 上限 + Supervisor 观测收据」，不新开第二套执行通道。
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any, Mapping

from .base import McpProtocolError, number_argument
from .supervisor_handlers import handle_supervisor_run_sandboxed_probe

CAPABILITIES = frozenset({
    "explore", "generate", "case_run", "assert_prepare", "assert_ingest",
    "traffic_capture", "traffic_replay", "surfaces", "validate", "redteam",
    "fuzz", "fuzz_concurrency", "fuzz_stateful", "differential_verify", "minimize",
})
ENGINE_DIR = Path(__file__).resolve().parents[1]
BLACKBOX_CLI = ENGINE_DIR / "blackbox" / "cli.py"
MAX_PARAM_STRING = 4096


def _param(arguments: Mapping[str, Any], name: str, *, required: bool = False) -> str | None:
    value = arguments.get(name)
    if value is None:
        if required:
            raise McpProtocolError(f"缺少参数 {name}", code=-32602)
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value or len(value) > MAX_PARAM_STRING:
        raise McpProtocolError(f"{name} 必须是非空字符串且不超过 {MAX_PARAM_STRING} 字符", code=-32602)
    return value.strip()


def _params(arguments: Mapping[str, Any]) -> dict[str, Any]:
    raw = arguments.get("params", {})
    if not isinstance(raw, dict) or len(raw) > 24:
        raise McpProtocolError("params 必须是至多 24 个键的对象", code=-32602)
    return dict(raw)


def _confined(root: Path, raw: str, *, must_exist: bool = True) -> Path:
    candidate = (root / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    if candidate != root and root not in candidate.parents:
        raise McpProtocolError(f"路径越出项目根目录: {raw}", code=-32602)
    if must_exist and not candidate.exists():
        raise McpProtocolError(f"路径不存在: {raw}", code=-32602)
    return candidate


def _write_seed(directory: Path, name: str, content: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


def _cli_command(capability: str, arguments: Mapping[str, Any], root: Path, out_dir: Path) -> list[str]:
    command = [sys.executable, str(BLACKBOX_CLI), capability.replace("_", "-")]
    params = _params(arguments)
    url = _param(arguments, "url")
    if capability == "explore":
        if not url:
            raise McpProtocolError("explore 需要 url", code=-32602)
        command += ["--url", url]
        if "max_pages" in params:
            command += ["--max-pages", str(int(params["max_pages"]))]
        if "max_depth" in params:
            command += ["--max-depth", str(int(params["max_depth"]))]
        if "deadline_s" in params:
            command += ["--deadline", str(float(params["deadline_s"]))]
    elif capability in {"case_run", "assert_prepare", "validate"}:
        case_path = _param(arguments, "case_path", required=True)
        command += ["--case", str(_confined(root, case_path))]
        if "timeout_s" in params:
            command += ["--timeout", str(float(params["timeout_s"]))]
    elif capability == "assert_ingest":
        verdicts = _param(arguments, "verdicts_path", required=True)
        command += ["--verdicts", str(_confined(root, verdicts))]
    elif capability == "traffic_capture":
        if not url:
            raise McpProtocolError("traffic_capture 需要 url", code=-32602)
        command += ["--url", url]
        if "max_records" in params:
            command += ["--max-records", str(int(params["max_records"]))]
    elif capability == "traffic_replay":
        traffic = _param(arguments, "traffic_path", required=True)
        command += ["--traffic", str(_confined(root, traffic))]
        if "repeat" in params:
            command += ["--repeat", str(int(params["repeat"]))]
        if params.get("allow_mutating") is True:
            command += ["--allow-mutating"]
    elif capability == "surfaces":
        command += ["--root", str(root)]
        if "changed" in params:
            changed = params["changed"]
            if not isinstance(changed, list) or not all(isinstance(item, str) for item in changed):
                raise McpProtocolError("params.changed 必须是字符串数组", code=-32602)
            command += ["--changed", ",".join(changed[:500])]
        if "base" in params:
            command += ["--base", str(params["base"])]
    elif capability == "generate":
        plan = _param(arguments, "plan_path", required=True)
        command += ["--plan", str(_confined(root, plan))]
    elif capability == "redteam":
        plan = _param(arguments, "plan_path", required=True)
        authorization = _param(arguments, "authorization_path", required=True)
        command += [
            "--plan", str(_confined(root, plan)),
            "--authorization", str(_confined(root, authorization)),
            "--execute", "--acknowledged",
        ]
        if "deadline_s" in params:
            command += ["--deadline", str(float(params["deadline_s"]))]
    else:
        raise McpProtocolError(f"blackbox CLI does not support capability {capability}", code=-32602)
    return command + ["--out", str(out_dir), "--json"]


def _engine_command(capability: str, arguments: Mapping[str, Any], root: Path, out_dir: Path) -> list[str]:
    params = _params(arguments)
    if capability == "fuzz":
        cmd = params.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise McpProtocolError("fuzz 需要 params.cmd（含 {input} 占位）", code=-32602)
        command = [sys.executable, str(ENGINE_DIR / "fuzzing" / "fuzz_input.py"), "--cmd", cmd,
                   "--out", str(out_dir), "--root", str(root)]
        input_path = _param(arguments, "input_path")
        if input_path:
            command += ["--input", str(_confined(root, input_path))]
        elif isinstance(params.get("input_content"), str):
            seed = _write_seed(out_dir, "seed.txt", params["input_content"])
            command += ["--input", str(seed)]
        elif isinstance(params.get("lang"), str):
            command += ["--lang", params["lang"]]
        else:
            raise McpProtocolError("fuzz 需要 input_path、params.input_content 或 params.lang", code=-32602)
        for key in ("count", "jobs", "seed"):
            if key in params:
                command += [f"--{key}", str(int(params[key]))]
        if "timeout" in params:
            command += ["--timeout", str(float(params["timeout"]))]
        return command
    if capability == "fuzz_concurrency":
        cmd = params.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise McpProtocolError("fuzz_concurrency 需要 params.cmd", code=-32602)
        command = [sys.executable, str(ENGINE_DIR / "fuzzing" / "concurrency_fuzzer.py"), "run",
                   "--root", str(root), "--cmd", cmd, "--json"]
        for key in ("threads", "iterations"):
            if key in params:
                command += [f"--{key}", str(int(params[key]))]
        if "timeout" in params:
            command += ["--timeout", str(float(params["timeout"]))]
        return command
    if capability == "fuzz_stateful":
        transitions = params.get("transitions")
        if not isinstance(transitions, (list, dict)) or not transitions:
            raise McpProtocolError("fuzz_stateful 需要 params.transitions 数组/对象", code=-32602)
        spec = _write_seed(out_dir, "transitions.json", json.dumps(transitions, ensure_ascii=False))
        command = [sys.executable, str(ENGINE_DIR / "fuzzing" / "stateful_fuzzer.py"), "run",
                   "--root", str(root), "--transitions", str(spec), "--json"]
        if "max_length" in params:
            command += ["--max-length", str(int(params["max_length"]))]
        return command
    if capability == "differential_verify":
        template = params.get("command_template")
        if not isinstance(template, str) or not template.strip():
            raise McpProtocolError("differential_verify 需要 params.command_template", code=-32602)
        raw_input = params.get("poc_input")
        if isinstance(raw_input, str) and raw_input.strip():
            seed = _write_seed(out_dir, "poc-input.txt", raw_input)
        elif isinstance(raw_input, (dict, list)):
            seed = _write_seed(out_dir, "poc-input.json", json.dumps(raw_input, ensure_ascii=False))
        else:
            raise McpProtocolError("differential_verify 需要字符串或 JSON 的 params.poc_input", code=-32602)
        command = [sys.executable, str(ENGINE_DIR / "fuzzing" / "differential_oracle.py"), "verify",
                   "--cmd", template, "--input", str(seed), "--json",
                   "--out", str(out_dir / "differential-report.json")]
        if "timeout" in params:
            command += ["--timeout", str(float(params["timeout"]))]
        if isinstance(params.get("workspace"), str):
            command += ["--workspace", str(_confined(root, params["workspace"]))]
        return command
    if capability == "minimize":
        cmd = params.get("cmd")
        check = params.get("check")
        if not isinstance(cmd, str) or not cmd.strip() or not isinstance(check, str) or not check.strip():
            raise McpProtocolError("minimize 需要 params.cmd 与 params.check", code=-32602)
        seed_path = _param(arguments, "input_path")
        if seed_path:
            seed = _confined(root, seed_path)
        elif isinstance(params.get("input_data"), str):
            seed = _write_seed(out_dir, "crash-input.txt", params["input_data"])
        else:
            raise McpProtocolError("minimize 需要 input_path 或 params.input_data", code=-32602)
        command = [sys.executable, str(ENGINE_DIR / "repair" / "minimize_repro.py"),
                   "--cmd", cmd, "--input", str(seed), "--check", check]
        if "timeout" in params:
            command += ["--timeout", str(float(params["timeout"]))]
        return command
    raise McpProtocolError(f"unsupported engine capability {capability}", code=-32602)


def _artifact_dir(service: Any, worker_id: str, capability: str) -> tuple[Path, Path, Path, Any]:
    root = Path(service.root).resolve()
    state = service.get_supervisor().status()
    claim = state.claims.get(worker_id)
    if claim is None or not claim.active:
        raise McpProtocolError("blackbox_run 要求 active claim；请先 claim 并 worker_start", code=-32602)
    artifact_root = (root / claim.artifact_root).resolve()
    if artifact_root != root and root not in artifact_root.parents:
        raise McpProtocolError("claim artifact_root 越出项目根目录", code=-32602)
    out_dir = artifact_root / "blackbox" / f"{capability}-{uuid.uuid4().hex[:8]}"
    return root, out_dir, artifact_root, claim


def _assert_redteam_gate(
    *,
    root: Path,
    artifact_root: Path,
    claim: Any,
    arguments: Mapping[str, Any],
) -> None:
    """Worker 红队门：显式确认 + 授权文件先于 claim 且不在 claim 可写区。"""
    if arguments.get("acknowledge_authorized") is not True:
        raise McpProtocolError(
            "redteam 要求 acknowledge_authorized=true（宿主/操作者必须确认已获得授权）",
            code=-32602,
        )
    authorization = _param(arguments, "authorization_path", required=True)
    path = _confined(root, authorization)
    if path == artifact_root or artifact_root in path.parents:
        raise McpProtocolError("redteam 授权文件不得位于本次 claim 的 artifact_root 内", code=-32602)
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        raise McpProtocolError(f"redteam 授权文件不可读: {authorization}", code=-32602) from exc
    claimed_at = float(claim.claimed_at)
    if mtime > claimed_at + 5.0:
        raise McpProtocolError(
            "redteam 授权文件晚于本次 claim 领取时刻；请让操作者先完成授权",
            code=-32602,
        )


def claim_artifact_rel(artifact_root: Path, root: Path) -> str:
    return artifact_root.relative_to(root).as_posix()


def handle_blackbox_run(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    service._require_role(arguments, "bugx_blackbox_run", "worker")
    worker_id = arguments.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise McpProtocolError("worker_id 必须是非空字符串", code=-32602)
    capability = arguments.get("capability")
    if not isinstance(capability, str) or capability not in CAPABILITIES:
        raise McpProtocolError(f"capability 必须是 {sorted(CAPABILITIES)} 之一", code=-32602)

    root, out_dir, artifact_root, claim = _artifact_dir(service, worker_id, capability)
    if capability == "redteam":
        _assert_redteam_gate(
            root=root, artifact_root=artifact_root, claim=claim, arguments=arguments,
        )
    if capability == "assert_ingest":
        work_dir = _param(arguments, "work_dir", required=True)
        out_dir = _confined(root, str(Path(claim_artifact_rel(artifact_root, root)) / work_dir))
    for identity in ("lease_id", "execution_id", "heartbeat_nonce"):
        value = arguments.get(identity)
        if not isinstance(value, str) or not value.strip():
            raise McpProtocolError(f"{identity} 必须是非空字符串", code=-32602)

    if capability in {"fuzz", "fuzz_concurrency", "fuzz_stateful", "differential_verify", "minimize"}:
        command = _engine_command(capability, arguments, root, out_dir)
    else:
        command = _cli_command(capability, arguments, root, out_dir)

    delegated = {
        "caller_role": "worker",
        "worker_id": worker_id,
        "lease_id": arguments["lease_id"],
        "execution_id": arguments["execution_id"],
        "heartbeat_nonce": arguments["heartbeat_nonce"],
        "command": command,
        "timeout_seconds": min(float(number_argument(arguments, "timeout_seconds", 60.0, minimum=0.5, maximum=60.0)), 60.0),
    }
    if "expected_revision" in arguments:
        delegated["expected_revision"] = arguments["expected_revision"]
    result = handle_supervisor_run_sandboxed_probe(service, delegated)
    return {
        **result,
        "capability": capability,
        "artifact_dir": str(out_dir.relative_to(root)),
    }
