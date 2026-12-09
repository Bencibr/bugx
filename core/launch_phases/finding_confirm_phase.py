#!/usr/bin/env python3
"""finding_confirm_phase.py — Finding 确认一条龙（DOC-257 优化 A）。

实测痛点（l4adv-full 全轮 24.6min 中确认段占 14min）：verify→confirm→
findings.json 物化→sync 四步靠宿主逐个手工拼 JSON，每次 schema 试错烧
1-2 分钟模型回合（shell 禁字符/argv 包装/双通道/oracle 文件化共 4 轮）。

本命令把全部机器步封进一条 CLI：

```
bugx engine findings-confirm --recipe <recipe.json> [--all-pending]
```

recipe.json 每项：{fingerprint, oracle_file, positive, negative}
（positive/negative 为不含 shell 禁字符的 python 代码串，引擎自动包装
`python3 -c`、自动打印观测行保证双通道、自动算 oracle_hash）。
`--all-pending` 模式下未列出的 pending 候选按 duplicate/rejected 处理需
显式 `--reject <fingerprint>:<class>:<reason>`。

执行序（全机器步，零宿主回合）：
  1. recipe 校验（禁字符预检、oracle 文件存在且独立于证据路径）
  2. bugx_supervisor_verify_finding（引擎双正例+负对照真跑）
  3. apply_decision 物化确认块
  4. findings.json 从 Supervisor 权威态整体重建（防半成品写坏）
  5. sync_finding_decisions
"""

from __future__ import annotations
# --- 引擎导入根（直接执行脚本时自举 core.* 命名空间）---
import argparse
import sys as _sys
from pathlib import Path as _Path

for _p in _Path(__file__).resolve().parents:
    if (_p / "core" / "bugx.md").is_file():
        if str(_p) not in _sys.path:
            _sys.path.insert(0, str(_p))
        break
del _p

import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

from core.secure_atomic import (
    atomic_write_json,
    atomic_write_text,
    open_secure_directory,
    remove_secure_directory,
)

if __package__:
    from core.launch_phases.common import resolve_project_root, supervisor_state_path
    from core.launch_phases import verify_loop
else:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from core.launch_phases.common import resolve_project_root, supervisor_state_path
    from core.launch_phases import verify_loop

_SHELL_TOKENS = (";", "&&", "||", "`", "$(", ">", "<")


def _precheck_code(code: str, label: str) -> None:
    for token in _SHELL_TOKENS:
        if token in code:
            raise SystemExit(
                f"[findings-confirm] {label} 含 shell 禁字符 {token!r}："
                "请改用换行分隔语句、chr() 构造载荷"
            )


def _strip_runner_wrapper(code: str) -> str:
    """剥掉 judge 习惯性带上的 `python3 -c` 外壳（2026-11-08 复盘）。

    引擎负责包装 argv；judge 按旧提示词给了整条 shell 命令时二次包装会
    SyntaxError。这里防御性归一化：外壳 → 代码体。
    """
    text = code.strip()
    for prefix in ("python3 -c", "python -c"):
        if text.startswith(prefix):
            body = text[len(prefix):].strip()
            if len(body) >= 2 and body[0] in "'\"" and body[-1] == body[0]:
                body = body[1:-1]
            return body.strip()
    return text


def _wrap(code: str, *, script_dir: Path | None = None) -> list[str]:
    from core.infra.fs_walk import default_python_executable

    body = _strip_runner_wrapper(code)
    exe = default_python_executable()
    if len(body) > 8192 and script_dir is not None:
        import hashlib as _hl
        import core.secure_atomic as secure_atomic

        script_dir.mkdir(parents=True, exist_ok=True)
        digest = _hl.sha256(body.encode("utf-8")).hexdigest()[:12]
        target = script_dir / f"confirm_neg_{digest}.py"
        secure_atomic.atomic_write_text(target, body, mode=0o600, parent_mode=0o700)
        return [exe, str(target)]
    return [exe, "-c", body]


# 正例专用 exec 包装：把「退出码归一化为 1/0」与「自动打印失败观测（双证据
# 通道）」收进引擎，不再依赖 judge 自觉遵守三条契约（2026-11-08 复盘：
# judge 只退非零不打印 → CANDIDATE 拒确认；exit 3 ≠ oracle 硬编码 1 →
# 拒确认；各烧 1 个宿主回合）。模块 docstring 承诺的"自动打印观测行"
# 由此真正落地。意外异常按 0 处理（fail-toward-gate：坏 recipe 拒确认，
# 不误升 confirmed），rc 打印在 stdout 供诊断。
_POS_EXEC_TEMPLATE = (
    "import sys as _s\n"
    "_g = {{'__name__': '__bugx_verification__'}}\n"
    "_rc = 0\n"
    "try:\n"
    "    exec(compile({src!r}, 'verification-positive', 'exec'), _g)\n"
    "except SystemExit as _e:\n"
    "    _rc = _e.code if isinstance(_e.code, int) else 1\n"
    "except BaseException as _e:\n"
    "    _rc = 0\n"
    "    print('BUGX_VERIFY_POSITIVE unexpected-error=%s' % (type(_e).__name__,))\n"
    "print('BUGX_VERIFY_POSITIVE rc=%s' % (_rc,))\n"
    "_s.exit(1 if _rc else 0)\n"
)


def _wrap_positive(code: str, *, script_dir: Path | None = None) -> list[str]:
    from core.infra.fs_walk import default_python_executable

    rendered = _POS_EXEC_TEMPLATE.format(src=_strip_runner_wrapper(code))
    exe = default_python_executable()
    if len(rendered) > 8192 and script_dir is not None:
        import hashlib as _hl
        import core.secure_atomic as secure_atomic

        script_dir.mkdir(parents=True, exist_ok=True)
        digest = _hl.sha256(rendered.encode("utf-8")).hexdigest()[:12]
        target = script_dir / f"confirm_pos_{digest}.py"
        secure_atomic.atomic_write_text(target, rendered, mode=0o600, parent_mode=0o700)
        return [exe, str(target)]
    return [exe, "-c", rendered]


def _read_verdicts_payload(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        # judge 自写裁决常见裸控制字符（字符串里嵌字面换行）——宽容复解析。
        return json.loads(path.read_text(encoding="utf-8"), strict=False)


def _load_verdicts_entries(verdicts_path: Path) -> list[Any]:
    """读取单个裁决文件，或目录下全部 ``*.json`` 裁决并合并。

    2026-12-05 tokcaddy 实测：宿主把 judge 波次临时目录直接传给
    ``findings-confirm --from-verdicts``，旧实现 ``read_text`` 抛
    ``IsADirectoryError``（core_command_crashed）。目录输入按文件序合并，
    空目录显式报错；单个文件保持原语义。
    """
    path = Path(verdicts_path)
    if path.is_dir():
        files = sorted(path.glob("*.json"))
        if not files:
            raise ValueError(f"{path} 下没有 *.json 裁决文件")
        entries: list[Any] = []
        for file in files:
            payload = _read_verdicts_payload(file)
            entries.extend(payload if isinstance(payload, list) else [payload])
        return entries
    payload = _read_verdicts_payload(path)
    return payload if isinstance(payload, list) else [payload]


def build_recipes_from_verdicts(verdicts_path: Path) -> Path:
    """从 judge 裁决自动生成 recipes（复用 verification_hints，oracle 文件确定性生成）。

    judge 在裁决里给出 assert 型正/负命令后，宿主不再手写配方——
    oracle 文件内容由指纹确定性描述，hash 自算。缺 hints 的条目报错留待人工。
    """
    entries = _load_verdicts_entries(Path(verdicts_path))
    recipes: list[dict[str, Any]] = []
    for verdict in entries:
        if not isinstance(verdict, dict):
            continue
        for finding in verdict.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            hints = finding.get("verification_hints") or {}
            # judge 两种写法都认：包装格式 verification_hints{positive,negative}
            # 或 finding 顶层 verification_positive/verification_negative
            pos = str(hints.get("positive") or finding.get("verification_positive") or "")
            neg = str(hints.get("negative") or finding.get("verification_negative") or "")
            fp = str(finding.get("fingerprint") or "").strip()
            if not (fp and pos and neg):
                print(f"[findings-confirm] 跳过 {fp[:44]}：缺 verification_positive/negative")
                continue
            oracle_dir = resolve_project_root() / ".bugx" / "knowledge" / "oracles"
            oracle_dir.mkdir(parents=True, exist_ok=True)
            slug = hashlib.sha256(fp.encode()).hexdigest()[:12]
            oracle_rel = f".bugx/knowledge/oracles/{slug}.txt"
            # 被测仓库是不可信输入：oracle 文件必须原子写且拒绝符号链接目标，
            # 否则预建的同名链接可把内容注入任意可写路径。
            atomic_write_text(
                oracle_dir / f"{slug}.txt",
                f"fingerprint={fp}\nseverity={finding.get('severity')}\n"
                f"positive: 漏洞存在时非零退出（judge 裁决附带）\n"
                f"negative: 安全输入下 0 退出\n",
                mode=0o600,
            )
            recipes.append({
                "fingerprint": fp, "oracle_file": oracle_rel,
                "positive": pos, "negative": neg,
            })
    out = _write_generated_recipes(recipes)
    print(f"[findings-confirm] 自动生成 {len(recipes)} 条 recipe → {out}")
    return out


_RECIPES_CONTAINER = "bugx-recipes"


def _generated_recipes_dir() -> tuple[Path, Path]:
    """D13：为一次调用建立私有配方目录，返回 ``(文件路径, 可信根)``。

    旧实现把配方写到 ``<tmp>/recipes-<秒级时间戳>.json``：路径可预测、位于
    世界可写目录、``write_text`` 跟随符号链接 ⇒ 任何本地用户可预建同名链接
    把 JSON 注入受害者文件，或抢先占位读走裁决内容。
    """
    temp_root = Path(tempfile.gettempdir())
    run_dir = temp_root / _RECIPES_CONTAINER / f"run-{os.getpid()}-{secrets.token_hex(4)}"
    dirfd = open_secure_directory(run_dir, root=temp_root, mode=0o700)
    try:
        return Path(os.path.abspath(str(run_dir / "recipes.json"))), temp_root
    finally:
        os.close(dirfd)


def _write_generated_recipes(recipes: list[dict[str, Any]]) -> Path:
    out, _root = _generated_recipes_dir()
    atomic_write_json(out, recipes, mode=0o600, parent_mode=0o700)
    return out


def discard_generated_recipes(recipes_path: Path) -> bool:
    """物理清除本次生成的私有配方目录，并断言链接与目录都不复存在。"""
    temp_root = Path(tempfile.gettempdir())
    target = Path(os.path.abspath(str(recipes_path))).parent
    container = temp_root / _RECIPES_CONTAINER
    if target.parent != container or not target.name.startswith("run-"):
        # 用户自带的 --recipe 文件不属于引擎，绝不误删。
        return False
    remove_secure_directory(target, root=temp_root)
    return not target.exists() and not target.is_symlink()


def _pending_fingerprints(state: Any) -> list[str]:
    """Supervisor 权威态里尚未裁决的 finding 指纹。"""
    pending: list[str] = []
    for finding in getattr(state, "findings", ()) or ():
        data = finding if isinstance(finding, dict) else getattr(finding, "to_dict", dict)()
        confirmation = data.get("confirmation")
        decided = isinstance(confirmation, dict) and confirmation.get("decision")
        if decided:
            continue
        fingerprint = str(data.get("fingerprint") or "").strip()
        if fingerprint:
            pending.append(fingerprint)
    return pending


def confirm(
    recipes_path: Path,
    rejects: list[tuple[str, str, str]],
    *,
    all_pending: bool = False,
) -> int:
    """执行确认一条龙。

    ``all_pending`` 是文档承诺的语义：recipe 只列出**已备好 oracle** 的候选，
    其余 pending 候选不得留在半成品状态——它们统一按 ``insufficient_evidence``
    驳回，而不是被静默忽略（此前 ``--all-pending`` 完全不生效，未列出的 pending
    既不确认也不驳回，findings.json 于是永远停在未裁决态）。
    """
    from core.supervisor import audit_supervisor
    from core.ledger import finding_confirmation
    from core.ledger.finding_verification import (
        diagnose_verification_error,
        diagnose_verification_receipt,
        snapshot_target_hashes,
        validate_python_poc_pair,
        verify_target_hashes_unchanged,
    )

    # 用模块级引用（可被测试替换）；函数内重新 import 会绕过 monkeypatch。
    root = resolve_project_root().resolve()
    state_dir = supervisor_state_path().parent
    supervisor = audit_supervisor.Supervisor(root, state_path=supervisor_state_path())
    state = supervisor.status()
    findings_by_fp: dict[str, dict[str, Any]] = {}
    for raw_f in getattr(state, "findings", ()) or ():
        f_dict = raw_f if isinstance(raw_f, dict) else getattr(raw_f, "to_dict", dict)()
        f_fp = str(f_dict.get("fingerprint") or "").strip()
        if f_fp:
            findings_by_fp[f_fp] = f_dict
    recipes = json.loads(Path(recipes_path).read_text(encoding="utf-8"))
    if isinstance(recipes, dict):
        recipes = [recipes]

    done = failed = 0
    for item in recipes:
        fp = str(item.get("fingerprint") or "").strip()
        oracle_file = str(item.get("oracle_file") or "").strip()
        pos, neg = str(item.get("positive") or ""), str(item.get("negative") or "")
        if not (fp and oracle_file and pos and neg):
            print(f"[findings-confirm] ✗ 条目缺字段: {str(item)[:80]}")
            failed += 1
            continue
        _precheck_code(pos, f"{fp} positive")
        _precheck_code(neg, f"{fp} negative")
        oracle_path = root / oracle_file
        if not oracle_path.is_file():
            print(f"[findings-confirm] ✗ oracle 文件不存在: {oracle_file}")
            failed += 1
            continue
        vdir = verify_loop.verify_dir_for_finding(state_dir, fp)
        finding_meta = findings_by_fp.get(fp, {"fingerprint": fp})
        rel_file, _ = verify_loop._extract_target_file_and_line(finding_meta)
        ast_diag = validate_python_poc_pair(
            _strip_runner_wrapper(pos),
            _strip_runner_wrapper(neg),
            finding_key=fp,
            attempt=1,
            target_hints=(),
        )
        if ast_diag is not None:
            diag_path = verify_loop.record_attempt_diagnostic(vdir, ast_diag)
            print(f"[findings-confirm] ✗ anti-gaming {fp[:44]} ({ast_diag.failure_code}): {ast_diag.summary} → {diag_path.name}")
            failed += 1
            continue
        before_hashes = snapshot_target_hashes(root, [rel_file] if rel_file else [])
        recipe = {
            "positive": {"argv": _wrap_positive(pos),
                          "oracle": {"kind": "exit_code", "expected_exit_code": 1}},
            "negative_control": {"argv": _wrap(neg),
                                  "oracle": {"kind": "exit_code", "expected_exit_code": 0}},
            "cwd": ".", "timeout_seconds": 30,
            "oracle_reference": oracle_file,
            "oracle_hash": hashlib.sha256(oracle_path.read_bytes()).hexdigest(),
        }
        try:
            verify_res = supervisor.verify_finding(finding=fp, recipe=recipe)
        except audit_supervisor.SupervisorError as exc:
            diag = diagnose_verification_error(exc, attempt=1, finding_key=fp, stage="supervisor_verify")
            diag_path = verify_loop.record_attempt_diagnostic(vdir, diag)
            print(f"[findings-confirm] ✗ verify {fp[:44]} ({diag.failure_code}): {str(exc)[:140]} → {diag_path.name}")
            failed += 1
            continue
        tampered = verify_target_hashes_unchanged(root, before_hashes)
        if tampered:
            diag = diagnose_verification_error(
                f"PoC modified target source file(s): {', '.join(tampered)}",
                attempt=1, finding_key=fp, failure_code="source_tampered_rejected", stage="anti_tamper",
            )
            diag_path = verify_loop.record_attempt_diagnostic(vdir, diag)
            print(f"[findings-confirm] ✗ source-tampered {fp[:44]}: {tampered} → {diag_path.name}")
            failed += 1
            continue
        receipt = verify_res.get("receipt") if isinstance(verify_res, Mapping) else {}
        v_status = str(verify_res.get("status") or (receipt.get("status") if isinstance(receipt, Mapping) else ""))
        if v_status and v_status != "CONFIRMED":
            diag = diagnose_verification_receipt(receipt if isinstance(receipt, Mapping) else {}, attempt=1, finding_key=fp)
            diag_path = verify_loop.record_attempt_diagnostic(vdir, diag)
            print(f"[findings-confirm] ✗ verify-not-confirmed {fp[:44]} ({diag.failure_code}): {diag.summary} → {diag_path.name}")
            failed += 1
            continue
        # F-RSI-20261118-009 / P0-D04：从输入 item 读取定级补录（原从 recipe 读取恒为 None）
        recipe_severity = str(item.get("severity") or "").strip() or None
        try:
            supervisor.confirm_finding(
                finding=fp, decision="confirmed",
                reason="findings-confirm 一条龙：引擎双正例+负对照实跑 CONFIRMED",
                root_cause_verified=True,
                oracle={"tier": "differential", "provenance_kind": "runtime-invariant",
                         "reference": oracle_file},
                severity=recipe_severity,
            )
            print(f"[findings-confirm] ✓ confirmed {fp[:52]}")
            done += 1
        except audit_supervisor.SupervisorError as exc:
            print(f"[findings-confirm] ✗ confirm {fp[:44]}: {str(exc)[:140]}")
            failed += 1

    if all_pending:
        covered = {str(item.get("fingerprint") or "").strip() for item in recipes}
        covered |= {spec[0] for spec in rejects}
        for fingerprint in _pending_fingerprints(state):
            if fingerprint in covered:
                continue
            rejects = [*rejects, (
                fingerprint, "insufficient_evidence",
                "findings-confirm --all-pending：未提供可执行 oracle，按证据不足驳回",
            )]

    for spec in rejects:
        fp, klass, reason = spec
        try:
            supervisor.confirm_finding(
                finding=fp, decision="rejected", reason=reason, rejection_class=klass,
            )
            print(f"[findings-confirm] ✓ rejected({klass}) {fp[:48]}")
            done += 1
        except audit_supervisor.SupervisorError as exc:
            print(f"[findings-confirm] ✗ reject {fp[:44]}: {str(exc)[:120]}")
            failed += 1

    # findings.json 从 Supervisor 权威态整体重建（apply_decision 的返回是
    # 决策记录而非完整 finding——实测误用会把正文字段清空）
    if done:
        _materialize_findings(root, supervisor)
    print(f"[findings-confirm] 完成：ok={done} failed={failed}")
    return 0 if failed == 0 else 1


def _materialize_findings(root: Path, supervisor: Any) -> None:
    findings_path = supervisor_state_path().parent.parent / "findings.json"
    # L4：按当前 runtime 自动刷新 run_binding——轮次推进后沿用旧 binding
    # 会被 post 的 findings_binding_mismatch 挡下（实测手工改过两次）。
    runtime_path = findings_path.parent / "state" / "runtime.json"
    runtime: dict = {}
    if runtime_path.is_file():
        try:
            runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            runtime = {}
    state = supervisor.status()
    if not findings_path.is_file():
        if not getattr(state, "findings", None):
            return
        # 派生视图从未落盘（judge --settle 后直接 findings-confirm 的正常路径）：
        # 先按 auto_build 的同一口径生成骨架，再把权威态整体写回。缺了这一步
        # 结算侧读不到任何 Finding（2026-12-07 联调实测被结算成 no-findings，
        # 手工判读回路（review_mode=manual）整轮新增发现记 0）。
        from core.launch_phases.finding_settlement import auto_build_findings_json
        if auto_build_findings_json(runtime) is None:
            return
    payload = json.loads(findings_path.read_text(encoding="utf-8"))
    findings = []
    for index, f in enumerate(state.findings, 1):
        item = {k: v for k, v in f.items()
                if k not in ("verification", "verification_confirmed", "candidate_key")}
        item.setdefault("id", f.get("fingerprint") or f"F-life-1-round-1-{index}")
        findings.append(item)
    payload["findings"] = findings
    payload.setdefault("schema_version", 1)
    if runtime.get("run_id"):
        payload["run_id"] = runtime["run_id"]
        payload["run_binding"] = {
            "run_id": runtime.get("run_id"),
            "lifecycle_id": runtime.get("lifecycle_id"),
            "round": runtime.get("round"),
        }
    dur = payload.get("duration_seconds")
    if not isinstance(dur, (int, float)) or dur <= 0:
        sv_start = getattr(state, "round_started_at", None) or getattr(state, "started_at", None)
        if isinstance(sv_start, (int, float)) and sv_start > 0:
            payload["duration_seconds"] = max(1, int(round(time.time() - float(sv_start))))
        else:
            payload.setdefault("duration_seconds", 0)
    findings_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    print(f"[findings-confirm] findings.json 已从 Supervisor 权威态重建（{len(findings)} 条）")


def _reject_triplet(value: str) -> tuple[str, str, str]:
    """``<fingerprint>:<class>:<reason>``；格式错误由 argparse 直接拒绝。"""
    parts = value.split(":", 2)
    if len(parts) != 3 or not all(part.strip() for part in parts):
        raise argparse.ArgumentTypeError(
            "格式必须是 <fingerprint>:<rejection_class>:<reason>"
        )
    return parts[0].strip(), parts[1].strip(), parts[2].strip()


def prepare_verify_bundles(
    fingerprints: list[str] | None = None,
    *,
    max_attempts: int = verify_loop.DEFAULT_MAX_ATTEMPTS,
) -> int:
    """为 pending 候选生成独立验证员盲审包 VerifyBundle（P0 D-01）。"""
    from core.supervisor import audit_supervisor

    max_attempts = verify_loop.normalize_max_attempts(max_attempts)
    root = resolve_project_root().resolve()
    state_dir = supervisor_state_path().parent
    supervisor = audit_supervisor.Supervisor(root, state_path=supervisor_state_path())
    state = supervisor.status()
    wanted = {fp.strip() for fp in (fingerprints or []) if fp and fp.strip()}

    generated: list[dict[str, str]] = []
    for raw_f in getattr(state, "findings", ()) or ():
        f_dict = raw_f if isinstance(raw_f, dict) else getattr(raw_f, "to_dict", dict)()
        confirmation = f_dict.get("confirmation")
        if isinstance(confirmation, dict) and confirmation.get("decision"):
            continue
        fp = str(f_dict.get("fingerprint") or "").strip()
        if not fp or (wanted and fp not in wanted):
            continue
        bundle_path, _ = verify_loop.build_verify_bundle(
            root, state_dir, f_dict, attempt=1, max_attempts=max_attempts,
        )
        generated.append({"fingerprint": fp, "bundle_path": str(bundle_path)})
        print(f"[findings-confirm] ✓ verify-bundle {fp[:48]} → {bundle_path}")

    if not generated:
        print("[findings-confirm] 未找到匹配的 pending 候选")
        return 1
    print(f"[findings-confirm] 已生成 {len(generated)} 份盲审 VerifyBundle（协议：core/prompts/stages/stage_verify.md）")
    return 0


def run_verify_attempt_file(
    attempt_path: Path,
    *,
    max_attempts: int = verify_loop.DEFAULT_MAX_ATTEMPTS,
) -> int:
    """消费独立验证员提交的单轮 attempt JSON 并执行引擎验证/自纠错推进（P0 D-02~D-05）。"""
    from core.supervisor import audit_supervisor

    max_attempts = verify_loop.normalize_max_attempts(max_attempts)
    root = resolve_project_root().resolve()
    state_dir = supervisor_state_path().parent
    supervisor = audit_supervisor.Supervisor(root, state_path=supervisor_state_path())
    state = supervisor.status()
    findings_by_fp: dict[str, dict[str, Any]] = {}
    for raw_f in getattr(state, "findings", ()) or ():
        f_dict = raw_f if isinstance(raw_f, dict) else getattr(raw_f, "to_dict", dict)()
        f_fp = str(f_dict.get("fingerprint") or "").strip()
        if f_fp:
            findings_by_fp[f_fp] = f_dict

    payload = json.loads(Path(attempt_path).read_text(encoding="utf-8"))
    items = payload if isinstance(payload, list) else [payload]
    settled_any = False
    has_failure = False

    for item in items:
        if not isinstance(item, Mapping):
            has_failure = True
            continue
        fp = str(item.get("fingerprint") or "").strip()
        if not fp or fp not in findings_by_fp:
            print(f"[findings-confirm] ✗ 未知 finding fingerprint: {fp[:48]}")
            has_failure = True
            continue
        result = verify_loop.execute_verify_attempt(
            root=root,
            state_dir=state_dir,
            supervisor=supervisor,
            finding=findings_by_fp[fp],
            positive=str(item.get("positive") or ""),
            negative=str(item.get("negative") or ""),
            max_attempts=max_attempts,
        )
        status = str(result.get("status") or "")
        print(json.dumps(result, ensure_ascii=False))
        if status in {"CONFIRMED", "REJECTED", "STALLED"}:
            settled_any = True
        if status not in {"CONFIRMED"}:
            has_failure = True

    if settled_any:
        _materialize_findings(root, supervisor)
    return 0 if not has_failure else 1


def build_parser() -> argparse.ArgumentParser:
    """``bugx engine findings-confirm`` 的**唯一**参数契约。

    历史缺陷：本模块 docstring 与 ``core/host_runtime/autonomous_runner.py`` 的
    Worker 指令都写 ``--recipe <recipe.json>`` / ``--all-pending``，但 ``main()``
    只手工扫 ``--from-verdicts`` / ``--reject``，把 ``--recipe`` 当成位置参数，
    于是文档里的标准调用一律报「缺少 recipe 文件」。参数契约收敛到这里，
    文档与实现的双向一致契约以本注释为准。
    """
    parser = argparse.ArgumentParser(
        prog="bugx engine findings-confirm",
        description="Finding 确认一条龙与独立验证员盲审闭环：校验 recipe / 盲审包 → 引擎双正例+负对照实跑 → 诊断自纠错 → 物化确认块。",
    )
    parser.add_argument(
        "recipes", nargs="?", metavar="RECIPE",
        help="recipe JSON 文件（含 {fingerprint, oracle_file, positive, negative} 列表）",
    )
    parser.add_argument(
        "--recipe", dest="recipe_opt", metavar="RECIPE",
        help="recipe JSON 文件的显式写法（等价于位置参数，文档以此为准）",
    )
    parser.add_argument(
        "--all-pending", action="store_true",
        help="把未在 recipe 中列出的 pending 候选一并处理；未给 --reject 的一律拒绝",
    )
    parser.add_argument(
        "--reject", action="append", type=_reject_triplet, default=[],
        metavar="FP:CLASS:REASON",
        help="显式驳回某候选（可重复）；<class> ∈ duplicate/rejected 等标准归类",
    )
    parser.add_argument(
        "--defer", action="append", type=_defer_pair, default=[],
        metavar="FP:REASON",
        help="owner 显式顺延未终态候选到下一轮（可重复；不计命、不阻塞本轮结算，"
             "默认 7 天失效，终态候选拒绝顺延）",
    )
    parser.add_argument(
        "--from-verdicts", action="store_true",
        help="输入文件是 judge verdicts（自动生成 recipe）而不是 recipe 本身",
    )
    parser.add_argument(
        "--prepare-verify", nargs="*", metavar="FP",
        help="为指定（或全部 pending）候选生成独立验证员盲审包 VerifyBundle（P0）",
    )
    parser.add_argument(
        "--verify-attempt", dest="verify_attempt", metavar="ATTEMPT_JSON",
        help="提交独立验证员单轮输出 JSON，执行 Anti-Gaming + 双正例负对照 + 报错诊断推进（P0）",
    )
    parser.add_argument(
        "--max-attempts", dest="max_attempts", type=int, default=verify_loop.DEFAULT_MAX_ATTEMPTS,
        help=f"单条 Finding 报错自纠错最大重试次数（1..{verify_loop.HARD_MAX_ATTEMPTS}，默认 {verify_loop.DEFAULT_MAX_ATTEMPTS}）",
    )
    return parser


def _defer_pair(value: str) -> tuple[str, str]:
    """解析 ``FP:REASON``（两段均非空）。"""
    fingerprint, sep, reason = str(value).partition(":")
    if not fingerprint.strip() or not sep or not reason.strip():
        raise argparse.ArgumentTypeError(
            "--defer 用法 FP:REASON（指纹与理由都必须非空）"
        )
    return fingerprint.strip(), reason.strip()


def defer_findings(pairs: list[tuple[str, str]]) -> int:
    """DOC-20261130-K：登记 owner 顺延（非终态候选 → 下一轮继续裁决）。

    只读 ``findings.json`` 定位候选（不写它：V2 封章绑定内容哈希），顺延
    记录写入同目录 ``findings-deferrals.json``。终态/未知指纹一律拒绝。
    """
    from core.launch_phases import finding_deferrals as deferrals
    from core.launch_phases.session_runtime import baseline_json

    findings_path = supervisor_state_path().parent.parent / "findings.json"
    if findings_path.is_symlink() or not findings_path.is_file():
        print(
            f"[findings-confirm] ✗ findings.json 不存在: {findings_path}；"
            "请先完成 findings sync/collect 再登记顺延"
        )
        return 2
    try:
        payload = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"[findings-confirm] ✗ findings.json 不可读: {exc}")
        return 2
    findings = payload.get("findings") if isinstance(payload, dict) else None
    if not isinstance(findings, list):
        print("[findings-confirm] ✗ findings.json 缺少 findings 数组")
        return 2
    by_key: dict[str, dict[str, Any]] = {}
    for item in findings:
        if not isinstance(item, dict):
            continue
        for key in (item.get("fingerprint"), item.get("id")):
            if isinstance(key, str) and key.strip():
                by_key.setdefault(key.strip(), item)
    round_no: int | None = None
    try:
        round_no = int((baseline_json() or {}).get("round") or 0) or None
    except Exception:
        round_no = None
    lifecycle_root = findings_path.parent
    failures = 0
    for fingerprint, reason in pairs:
        finding = by_key.get(fingerprint)
        if finding is None:
            print(f"[findings-confirm] ✗ 未找到 fingerprint/id: {fingerprint}")
            failures += 1
            continue
        try:
            deferrals.set_deferral(
                lifecycle_root, finding, reason=reason, round_no=round_no,
            )
        except deferrals.DeferralError as exc:
            print(f"[findings-confirm] ✗ {fingerprint}: {exc}")
            failures += 1
            continue
        print(
            f"[findings-confirm] ✓ 已顺延 {fingerprint}"
            f"（{deferrals.MAX_DEFERRAL_AGE_SECONDS / 86400:.0f} 天失效，"
            f"本轮不计命）: {reason[:60]}"
        )
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # argparse 用 exit(2) 表示用法错误
        return int(exc.code or 2)
    if getattr(args, "defer", None):
        return defer_findings(args.defer)
    if args.prepare_verify is not None:
        return prepare_verify_bundles(args.prepare_verify, max_attempts=args.max_attempts)
    if args.verify_attempt:
        return run_verify_attempt_file(Path(args.verify_attempt), max_attempts=args.max_attempts)
    rejects: list[tuple[str, str, str]] = list(args.reject or [])
    source = args.recipe_opt or args.recipes
    if not source:
        parser.print_usage()
        print(
            "用法：bugx engine findings-confirm --recipe <recipes.json> "
            "[--all-pending] [--reject <fp>:<class>:<reason> ...]\n"
            "  或：bugx engine findings-confirm --prepare-verify [FP ...]\n"
            "  或：bugx engine findings-confirm --verify-attempt <attempt.json> [--max-attempts 3]"
        )
        return 2
    if args.from_verdicts:
        try:
            generated = build_recipes_from_verdicts(Path(source))
        except (OSError, ValueError) as exc:
            print(f"[findings-confirm] ✗ 无法读取裁决输入: {exc}")
            return 2
        try:
            return confirm(generated, rejects, all_pending=args.all_pending)
        finally:
            # 物理零残留：引擎自建的私有配方目录用完即清（含异常分支）。
            discard_generated_recipes(generated)
    return confirm(Path(source), rejects, all_pending=args.all_pending)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
