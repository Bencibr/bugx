#!/usr/bin/env python3
"""judge_phase.py — 判读式并发审计的宿主编排（DOC-257）。

两段式命令，机器与 AI 各司其职：

``bugx engine judge``
    宿主确定性完成：core 批量 claim → 边界电池实跑 → artifact/收据落盘 →
    输出 N 个判读包提示词（宿主并发派给 judge 子代理，一回合出裁决）。

``bugx engine judge --settle <verdicts.json>``
    宿主确定性完成：解析裁决 → 实跑每条 finding 的复现命令取证 →
    构造 checkpoint payload → 提交 supervisor。全程零模型回合。

``bugx engine judge --relay`` / ``--calibrate --model <provider/model>``
    云端判读中继与模型校准（``judge_relay``）：判读包经出网视图交给服务端
    配置的第三方模型，裁决回本地，结算仍走 ``--settle``。

判读包与裁决持久化在 lifecycle ``state/judge/`` 下，中断可恢复；
claim 由宿主 core 通道预占，judge 子代理不持有任何租约。
"""

from __future__ import annotations
# --- 引擎导入根（直接执行脚本时自举 core.* 命名空间）---
import sys as _sys
from pathlib import Path as _Path

for _p in _Path(__file__).resolve().parents:
    if (_p / "core" / "bugx.md").is_file():
        if str(_p) not in _sys.path:
            _sys.path.insert(0, str(_p))
        break
del _p

import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

if __package__:
    from core.launch_phases.common import resolve_project_root, supervisor_state_path
else:  # pragma: no cover - direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from core.launch_phases.common import resolve_project_root, supervisor_state_path

from core.supervisor import audit_supervisor
from core.planning import judge_pipeline, unit_kind


_RELAY_ENTRY_FLAGS = frozenset({"--relay", "--calibrate", "--list-calibration", "--revoke-calibration"})


def _judge_dir() -> Path:
    root = resolve_project_root()
    state = supervisor_state_path().parent
    judge = state / "judge"
    judge.mkdir(parents=True, exist_ok=True)
    return judge


def _heartbeat_session_runtime() -> None:
    """judge collect/settle 是无人值守的两段式长驻 CLI 阶段：续一次会话心跳。

    runtime 心跳过去只由 MCP 通道与编排阶段维护；宿主用 CLI 连续跑 judge
    波次时（tokcaddy 2026-12-05 实测：09:04 后 11 分钟无 MCP 通道），runtime
    在 600s 心跳超时后被孤儿裁决成 aborted，而审计实际仍在推进，最终 post
    会被 runtime_active 门拒绝。这里在每个 judge CLI 阶段边界续一次心跳；
    没有 MCP 通道的长判读空窗由 session-watchdog 以 judge claim 租约作为
    活性证据续约。无项目布局或 runtime 已终止时静默跳过，绝不阻断 judge。
    """
    try:
        from core import bugx_paths
        from core.launch_phases import session_runtime

        scope = bugx_paths.require(resolve_project_root())
    except (ImportError, OSError, ValueError, RuntimeError):
        return
    try:
        with session_runtime._pinned_runtime_paths(scope.runtime, scope.runtime_lock):
            session_runtime.heartbeat_runtime()
    except (OSError, ValueError, RuntimeError):
        return


def _pending_internal_units(supervisor: Any, limit: int) -> list[str]:
    """按调度优先序取可领取的内部单元（业务单元由门禁另行解锁）。"""
    state = supervisor.status()
    # unverified/partial/blocked 同样是待办债务：旧过滤器只认 pending/stale，
    # 导致电池无 passed 证据而降级的单元永远不会被重领（实测 8 个单元卡死）。
    pending = [
        unit for unit, status in (state.coverage or {}).items()
        if status in {"pending", "stale", "unverified", "partial", "blocked"}
        and unit_kind.is_internal(unit)
    ]
    try:
        from core.supervisor import task_scheduler
        sched = task_scheduler.shared_scheduler(resolve_project_root())
        return sched.rank_units(pending)[:limit]
    except Exception:
        return pending[:limit]


def _release_interrupted_judge_claims(
    supervisor: Any, state: Any, *, min_age_seconds: float = 120.0,
) -> int:
    """新一轮 collect 启动前，释放上一轮被中断的 judge 预占。

    judge 是两段式协议：collect 预占并跑电池 → 进程退出 → 宿主派判读 → settle
    收口。claim 不能绑定 collect 进程 PID（进程退出后 settle 仍需用同一 claim），
    因此 collect 被打断时官方孤儿回收的三条路都够不着：无 PID 不走死 PID 快通道、
    已 worker-start 不走预占超时、``judge-collect`` 不是声明免 PID 的宿主插件
    也不走静默回收——只能白等 1800s 租约。期间并发槽被占满，后续 collect 每个
    分组产生两次 ClaimRejected（实测 998 条、revision 暴涨）。

    这里只清理**明确属于上一轮**的 claim：provider=judge-collect、无 PID、
    领取时间早于 min_age_seconds。活动中的 collect 刚领的 claim 不会被误释放。
    """
    now = time.time()
    released = 0
    for worker_id, claim in list((state.claims or {}).items()):
        if not getattr(claim, "active", False):
            continue
        if str(getattr(claim, "provider", "") or "") != "judge-collect":
            continue
        if getattr(claim, "process_pid", None) is not None:
            continue
        claimed_at = getattr(claim, "claimed_at", None)
        if (
            isinstance(claimed_at, (int, float))
            and not isinstance(claimed_at, bool)
            and now - float(claimed_at) < min_age_seconds
        ):
            continue
        lease_id = getattr(claim, "lease_id", "")
        execution_id = getattr(claim, "execution_id", "")
        if not lease_id or not execution_id:
            continue
        try:
            result = supervisor.record_worker_failure(
                worker_id,
                lease_id=str(lease_id),
                execution_id=str(execution_id),
                reason="judge_collect_interrupted_orphan",
            )
        except Exception:
            continue
        if result is not None:
            released += 1
            _judge_log(
                "orphan_claim_reclaimed", worker=worker_id,
                reason="judge_collect_interrupted_orphan",
            )
    return released


def _register_battery_receipts(
    supervisor: Any,
    worker_id: str,
    claim: Any,
    evidence: list[dict[str, Any]],
    target_fingerprint: str,
) -> int:
    """把 judge 电池实跑产生的收据登记为 Supervisor 已观测执行。

    checkpoint 校验要求 passed 证据的 execution_receipt 必须先由当前 claim
    在当前目标下登记（digest → target_fingerprint）。judge 的电池是 core
    本地子进程，不经过 worker MCP 通道，此前只写 artifact 不登记，导致
    auto-clean 与 settle 的 covered 关单一律被拒。
    """
    registered = 0
    for item in evidence or []:
        if not isinstance(item, dict) or item.get("status") != "passed":
            continue
        receipt = item.get("execution_receipt")
        if not isinstance(receipt, Mapping):
            continue
        artifact_path = item.get("artifact_path")
        artifact_sha256 = item.get("artifact_sha256")
        if not artifact_path or not artifact_sha256:
            continue
        try:
            supervisor.register_observed_execution_receipt(
                worker_id,
                lease_id=str(claim.lease_id),
                execution_id=str(claim.execution_id),
                receipt=receipt,
                artifact_path=str(artifact_path),
                artifact_sha256=str(artifact_sha256),
                target_fingerprint=str(target_fingerprint),
            )
        except Exception as exc:
            print(f"[judge] ⚠ 收据登记失败 {artifact_path}：{str(exc)[:120]}")
            continue
        registered += 1
    return registered


_DEFAULT_LANG_WAIT_SECONDS = 25.0
_LANG_WAIT_MAX_SECONDS = 110.0


def _language_battery() -> Any:
    from core.planning import language_battery

    return language_battery


def _report_lang_checks(states: list[Any]) -> None:
    """非 ok 的语言检查每波提示一行（ok 不刷屏）。"""
    for state in states:
        if state.state in ("done", "running"):
            continue
        print(f"[judge] 语言编译检查不可用（单元按无编译证据派发）：{state.detail}")
        _judge_log("lang_check_unavailable", family=state.spec.family,
                   state=state.state, detail=state.detail)
    for state in states:
        result = state.result or {}
        if state.state != "done" or result.get("status") == "ok":
            continue
        summary = result.get("summary") or {}
        print(
            f"[judge] 语言编译检查 {state.spec.display} → {result.get('status')}"
            f"（通过 {summary.get('pass', 0)} / 有诊断 {summary.get('failed', 0)} /"
            f" 未判定 {summary.get('unknown', 0)}）{str(result.get('detail') or '')[:160]}"
        )
        _judge_log("lang_check_result", family=state.spec.family,
                   status=result.get("status"), summary=summary)


def _defer_unchecked_lang_units(
    root: Path, units: list[str], fingerprint: str, lang_wait: float | None,
) -> dict[str, str]:
    """语言编译检查门：编译类单元（TS/JS、Rust）只在其语言检查有终态结果后才派发。

    首次遇到某语言族时在后台拉起一次项目级编译/类型检查（结果按文件缓存）；
    这里最多原地等 ``lang_wait`` 秒，仍未完成的语言族对应的单元本波顺延——
    不 claim、不派判读，避免判读员在缺编译诊断的情况下定案，也避免更弱的
    asset 证据抢先把单元关成 covered。检查调度自身出错时不得阻断判读：
    返回空字典，单元照常派发（没有编译证据）。

    返回 {unit_id: 等待原因}。
    """
    lb = _language_battery()
    files = [judge_pipeline.unit_parts(unit)[0] for unit in units]
    compile_files = [f for f in files if lb.probe_family(f) in lb.COMPILE_FAMILIES]
    if not compile_files:
        return {}
    try:
        states = lb.ensure_checks(root, compile_files, fingerprint)
        lb.wait_for_checks(
            states,
            _DEFAULT_LANG_WAIT_SECONDS if lang_wait is None else lang_wait,
        )
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"[judge] ⚠ 语言编译检查调度失败，单元按无编译证据派发：{str(exc)[:120]}")
        _judge_log("lang_check_error", detail=str(exc)[:200])
        return {}
    _report_lang_checks(states)
    waiting = {
        state.spec.family: state.detail
        for state in states if state.state == "running"
    }
    if not waiting:
        return {}
    return {
        unit: waiting[lb.probe_family(file)]
        for unit, file in zip(units, files)
        if file and lb.probe_family(file) in waiting
    }


def _claim_business_flows(supervisor: Any, root: Path, rules: dict[str, Any]) -> int:
    """业务链路组合关单（DOC-257 续）：参与单元全 covered + 图边证据在案。

    judge v1 没有流程图探针；但自动业务链路是 project_graph 实测的调用边，
    两端单元若都已 covered，流本身可用"双端冒烟探针"（各自模块可导入）
    产出真实 passed 收据后机器关单，不再消耗判读回合。
    非 Python 参与单元的冒烟 = 复核各参与文件的编译证据全部通过；两种证据
    路径都不存在时不得关单。
    """
    from core.coverage import module_coverage
    state = supervisor.status()
    manifest = supervisor_state_path().parent / "module-coverage.md"
    if not manifest.is_file():
        return 0
    try:
        rows, _ = module_coverage.parse_manifest(manifest)
    except Exception:
        return 0
    by_number = {str(getattr(r, "number", "")): r for r in rows}
    coverage = state.coverage or {}
    number_to_unit: dict[str, str] = {}
    for unit in coverage:
        if unit_kind.is_internal(unit):
            num = unit.split(":", 2)[1]
            number_to_unit[num] = unit
    closed = 0
    for unit, status in list(coverage.items()):
        if not unit_kind.is_business(unit) or status == "covered":
            continue
        number = unit.split(":", 3)[1] if unit.count(":") >= 2 else ""
        row = by_number.get(number)
        if row is None:
            continue
        participants = [
            number_to_unit[p.strip()]
            for p in str(getattr(row, "participants", "") or "").split(",")
            if p.strip() in number_to_unit
        ]
        if not participants or any(coverage.get(u) != "covered" for u in participants):
            continue
        files = sorted({judge_pipeline.unit_parts(u)[0] for u in participants})
        fingerprint = state.target_fingerprint or supervisor.target_fingerprint
        py_files = [f for f in files if f.endswith(".py")]
        lang_files = [
            f for f in files
            if _language_battery().probe_family(f) in _language_battery().COMPILE_FAMILIES
        ]
        if not py_files and not lang_files:
            # 旧实现对非 Python 参与单元仍会跑「零导入」冒烟脚本（exit=0），把
            # 业务链路伪记成 covered；没有可执行的链路冒烟就不得关单。
            print(f"[judge] 业务链路 {unit} 暂不关单：参与单元没有可执行的链路冒烟 {files}")
            continue
        if lang_files:
            ready, missing = _language_battery().flow_compile_ready(root, lang_files, fingerprint)
            if not ready:
                print(f"[judge] 业务链路 {unit} 暂不关单：参与文件缺少通过的编译证据 {missing}")
                continue
        worker_id = f"worker-judge-flow-{number.lower()}"
        claim = None
        try:
            claim = supervisor.claim_worker(worker_id, unit_ids=[unit], lease_seconds=600)
        except audit_supervisor.ClaimRejected:
            # 单元已被本轮早先的 claim 占用：复用该活动 claim 落账，
            # 不白等 1200s 租约过期（实测手工预领后组合关单被卡）。
            holder = next(
                (c for c in state.claims.values()
                 if unit in (c.unit_ids or []) and c.state == "active"),
                None,
            )
            if holder is None:
                continue
            worker_id = holder.worker_id
            claim = holder
        if getattr(claim, "execution_state", "running") == "claimed":
            supervisor.start_worker(worker_id, provider="judge-flow")
        ev = None
        if py_files:
            modules = [judge_pipeline._module_name(f) for f in py_files]
            code = ("import importlib\n"
                    + "\n".join(f"importlib.import_module({m!r})" for m in modules)
                    + f"\nprint('flow_smoke_ok modules={len(modules)}')")
            py_ev = judge_pipeline.run_battery_probe(
                root, unit, root / claim.artifact_root, claim.lease_id, claim.execution_id,
                worker_id, state.run_id, fingerprint,
                code, round_no=state.round_no, desc=f"flow-smoke {unit}",
            )
            if py_ev is None or py_ev.get("exit_code") != 0:
                continue
            ev = py_ev
        if lang_files:
            lang_ev = _language_battery().flow_compile_evidence(
                root=root, unit_id=unit, participant_files=lang_files,
                artifact_root=root / claim.artifact_root, lease_id=claim.lease_id,
                execution_id=claim.execution_id, worker_id=worker_id,
                run_id=state.run_id, target_fingerprint=fingerprint,
                round_no=state.round_no,
            )
            if lang_ev is None:
                continue
            ev = lang_ev
        if ev is None:
            continue
        _register_battery_receipts(
            supervisor, worker_id, claim, [ev],
            state.target_fingerprint or supervisor.target_fingerprint,
        )
        supervisor.submit_checkpoint(
            worker_id,
            checkpoint_id=f"flow-{worker_id}",
            coverage={unit: "covered"},
            evidence={unit: ev},
            notes={unit: f"flow composed: participants covered + graph edge "
                         f"({getattr(row, 'evidence', '')})"},
            life_delta=0,
        )
        closed += 1
        print(f"[judge] ✓ 业务链路组合关单 {unit}")
    return closed


_LOG_ADAPTER = None


def _judge_log(event: str, **fields: Any) -> None:
    """结构化审计日志（JSONL，落 state/judge/judge-log.jsonl）。

    人读输出仍走 print；本函数只负责机器可读的事件流，便于事后逐跳复盘
    （此前日志只到终端，跨批次排查要靠翻 artifact 目录）。
    """
    global _LOG_ADAPTER
    try:
        record = {"ts": round(time.time(), 3), "event": event, **fields}
        path = _judge_dir() / "judge-log.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def _claim_and_start_judge(
    supervisor: Any,
    *,
    file_path: str,
    unit_group: list[str],
    unit: str,
    dangerous_units: set[str],
    group_is_risky: bool,
    root: Path,
    worker_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Phase A 单组领取 + 启动（DOC-20261130-F）。

    返回 ``(job, None)`` 成功；``(None, "skip")`` 可跳过（占用/启动失败，
    启动失败时已释放本组 claim）；``(None, "drift")`` 目标漂移——整批性
    失败，调用方须释放已建 claim 并交还宿主 rebind。原实现只 catch
    ClaimRejected，漂移异常逃逸成 CLI 未处理崩溃且 claim 泄漏（上一轮实测）。
    """
    try:
        claim = supervisor.claim_worker(
            worker_id, unit_ids=unit_group, lease_seconds=1800.0,
            allow_bundle=len(unit_group) > 1,
        )
    except audit_supervisor.InvalidCheckpoint as exc:
        _judge_log(
            "collect_drift_aborted", detail=str(exc)[:200],
            worker_id=worker_id, unit=unit,
        )
        print(
            "[judge] ✗ 目标漂移，终止本批领取："
            f"{str(exc)[:140]}\n"
            "  → 请宿主执行 `bugx supervisor rebind-target --root . "
            "--reason \"<原因>\"` 后重跑 judge collect"
        )
        return None, "drift"
    except audit_supervisor.ClaimRejected:
        # 文件被并发占用或 bundle 不可用：退回单单元领取，仍冲突则跳过。
        try:
            claim = supervisor.claim_worker(
                worker_id, unit_ids=[unit], lease_seconds=1800.0,
            )
            unit_group = [unit]
        except audit_supervisor.ClaimRejected as exc:
            print(f"[judge] 跳过 {unit_group[0]}：{str(exc)[:120]}")
            return None, "skip"
    try:
        supervisor.start_worker(worker_id, provider="judge-collect")
    except audit_supervisor.SupervisorError as exc:
        # start 失败（租约代数前进/目标漂移/预算耗尽等）：立即释放刚建的
        # claim（否则占容量直到租约到期），再跳过本组。
        release_error = ""
        try:
            supervisor.record_worker_failure(
                worker_id,
                lease_id=claim.lease_id,
                execution_id=claim.execution_id,
                reason=f"judge start failed: {str(exc)[:80]}",
            )
        except Exception as release_exc:  # noqa: BLE001
            release_error = f"；释放失败 {type(release_exc).__name__}: {str(release_exc)[:80]}"
        print(f"[judge] 跳过 {unit}：start 失败 {str(exc)[:100]}{release_error}")
        _judge_log(
            "collect_start_failed", worker_id=worker_id,
            unit=unit, detail=str(exc)[:200],
        )
        return None, "skip"
    return {
        "file_path": file_path,
        "unit_group": list(claim.unit_ids),
        "claim": claim,
        "worker_id": worker_id,
        "artifact_root": root / claim.artifact_root,
        "group_is_risky": group_is_risky,
        "dangerous": any(u in dangerous_units for u in claim.unit_ids),
    }, None


def collect(
    count: int = 8, claim_all: bool = False, lang_wait: float | None = None,
) -> int:
    """批量预占 + 电池取证 + 输出判读包。

    ``claim_all=True``（--all）：按文件分组的全部 pending 单元一次领完，
    宿主可一轮并发派发全部判读员，批次碎片化归零。
    """
    root = resolve_project_root()
    _heartbeat_session_runtime()
    supervisor = audit_supervisor.Supervisor(root, state_path=supervisor_state_path())
    state = supervisor.status()
    reclaimed = _release_interrupted_judge_claims(supervisor, state)
    if reclaimed:
        print(f"[judge] 自愈：释放上一轮中断遗留的 judge claim {reclaimed} 个")
        state = supervisor.status()
    # 全量候选池：rank 只定优先序。按文件分组打包（DOC-257 打包修复）：
    # 同文件的全部 pending 单元并成一个 bundle claim——电池逐符号取证、
    # 一个判读包覆盖整文件。旧实现一文件一单元，同文件剩余单元必须等
    # settle 释放 file 锁，15 单元碎成 4 批（实测 B3=2、B4=1 个单元）。
    rules = judge_pipeline.load_rules(resolve_project_root() / ".bugx")
    units = _pending_internal_units(supervisor, 100_000)
    if not units:
        closed = _claim_business_flows(supervisor, resolve_project_root(), rules)
        if closed:
            print(f"[judge] 业务链路组合关单 {closed} 条")
        else:
            print("[judge] 无可领取内部单元（业务链路需内部 100% 或参与单元未覆盖）")
        return 0
    fingerprint = state.target_fingerprint or supervisor.target_fingerprint
    deferred = _defer_unchecked_lang_units(root, units, fingerprint, lang_wait)
    if deferred:
        units = [unit for unit in units if unit not in deferred]
        if not units:
            print(
                f"[judge] {len(deferred)} 个单元等待语言编译检查（后台进行中），本波顺延："
                + "；".join(sorted(set(deferred.values())))
                + "\n  → 稍后重跑 collect；要原地等待可加 --lang-wait <秒>（上限 110）"
            )
            return 0
        print(
            f"[judge] {len(deferred)} 个单元等待语言编译检查，本波顺延"
            f"（其余 {len(units)} 个照常派发）"
        )
    by_file: dict[str, list[str]] = {}
    order: list[str] = []
    for unit in units:
        file_path, _ = judge_pipeline.unit_parts(unit)
        if file_path not in by_file:
            order.append(file_path)
            by_file[file_path] = []
        by_file[file_path].append(unit)
    # L1 分类粒度修复：claim 前先按符号静态平凡性切分——文件里任一风险符号
    # 不应把同文件其余平凡符号捆进判读（旧行为整文件分类）。
    dangerous_units: set[str] = set()
    plans: list[tuple[str, list[str], bool]] = []
    for file_path in order:
        try:
            file_source = (root / file_path).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            file_source = ""
        trivial_group: list[str] = []
        risky_group: list[str] = []
        profile_language = _language_battery().profile_language(file_path)
        for unit in by_file[file_path]:
            _, sym = judge_pipeline.unit_parts(unit)
            unit_slice = judge_pipeline.symbol_source(file_source, sym) if sym else file_source
            # 三级分级（单一真相源 risk_grade）：dangerous 命中风险 token 标签
            # （含反哺）或执行语料——AI 兜底必审级；unknown 仅是非白名单调用，
            # 可机器关单。旧实现把两者混为一谈，兜底会退化为全量送审。
            grade = judge_pipeline.risk_grade(
                unit_slice, rules=rules, language=profile_language,
            )
            if grade == "dangerous":
                dangerous_units.add(unit)
            (trivial_group if grade == "trivial" else risky_group).append(unit)
        for grp, is_risky in ((trivial_group, False), (risky_group, True)):
            if grp:
                plans.append((file_path, grp, is_risky))
    run_id = state.run_id
    fingerprint = state.target_fingerprint or supervisor.target_fingerprint
    packages: list[dict[str, Any]] = []
    auto_cleaned = 0
    # 规则是项目级资产（与错题集同级）：跨生命周期/跨轮次累积，
    # 不随 lifecycle state 目录轮换丢失。
    started = time.time()
    # Phase A（串行）：claim/start 必须串行改 Supervisor 状态。
    claimed_jobs: list[dict[str, Any]] = []
    for file_path, unit_group, group_is_risky in plans:
        if not claim_all and len(claimed_jobs) >= max(1, count):
            break
        unit = unit_group[0]
        worker_id = f"worker-judge-{uuid.uuid4().hex[:8]}"
        job, err = _claim_and_start_judge(
            supervisor,
            file_path=file_path, unit_group=list(unit_group), unit=unit,
            dangerous_units=dangerous_units, group_is_risky=group_is_risky,
            root=root, worker_id=worker_id,
        )
        if err == "drift":
            # DOC-20261130-F：漂移属整批性失败——立即释放本批已建 claim
            #（running 态），不留给租约到期/self-heal，然后交还宿主 rebind。
            for job_done in claimed_jobs:
                try:
                    supervisor.record_worker_failure(
                        job_done["worker_id"],
                        lease_id=job_done["claim"].lease_id,
                        execution_id=job_done["claim"].execution_id,
                        reason="collect_drift_aborted",
                    )
                except Exception:  # noqa: BLE001 - 释放失败不掩盖漂移主因
                    pass
            return 2
        if err == "skip" or job is None:
            continue
        claimed_jobs.append(job)
    # Phase B（并行）：电池是子进程 IO，组间无共享可变状态（各自
    # artifact_root），跨组并发执行——耗时主瓶颈（实测 collect 电池
    # 串行 ~13-16s/单元、一批 6-8 组 90-110s）由此收敛近线性。
    def _run_group_battery(job: dict[str, Any]) -> list[dict[str, Any]]:
        evidence: list[dict[str, Any]] = []
        for one_unit in job["unit_group"]:
            try:
                evidence.extend(judge_pipeline.run_battery(
                    root, one_unit, job["artifact_root"],
                    job["claim"].lease_id, job["claim"].execution_id,
                    job["worker_id"], run_id, fingerprint,
                    round_no=state.round_no, rules=rules,
                ))
            except Exception as exc:
                print(f"[judge] ⚠ 电池异常 {one_unit}：{str(exc)[:100]}")
        return evidence

    evidence_by_worker: dict[str, list[dict[str, Any]]] = {}
    if claimed_jobs:
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(4, max(1, len(claimed_jobs))),
        ) as pool:
            futures = {
                pool.submit(_run_group_battery, job): job for job in claimed_jobs
            }
            for fut in concurrent.futures.as_completed(futures):
                job = futures[fut]
                try:
                    evidence_by_worker[job["worker_id"]] = fut.result()
                except Exception as exc:
                    evidence_by_worker[job["worker_id"]] = []
                    print(f"[judge] ⚠ 组电池失败 {job['worker_id']}：{str(exc)[:120]}")
    # Phase C（串行）：分类/机器关单/判读包组装（改 Supervisor 状态）。
    for job in claimed_jobs:
        file_path = job["file_path"]
        unit_group = job["unit_group"]
        claim = job["claim"]
        worker_id = job["worker_id"]
        evidence = evidence_by_worker.get(worker_id, [])
        try:
            file_source = (root / file_path).read_text(
                encoding="utf-8", errors="ignore")
        except OSError:
            file_source = ""
        auto_units: list[str] = []
        auto_routes: dict[str, dict[str, object]] = {}
        pre: dict[str, Any] = {"route": "judge", "signals": [], "sentinel": False}
        group_signals: set[str] = set()
        for one_unit in claim.unit_ids:
            _, sym = judge_pipeline.unit_parts(one_unit)
            unit_slice = judge_pipeline.symbol_source(file_source, sym) if sym else file_source
            ev_unit = [e for e in evidence if e.get("_unit_id") == one_unit] or evidence
            pre_u = judge_pipeline.classify_unit(
                unit_slice, ev_unit, rules,
                language=_language_battery().profile_language(file_path),
            )
            # 组级信号并集聚合（2026-11-08 复盘修复）：last-write-wins 会被
            # 组内最后一个无信号单元（如 circle_area）把前面单元命中的风险
            # 标签（如 run_formula 的 code-exec）整组冲掉，judge 失去风险
            # 上下文、AI 兜底也不触发。语义：组内任一单元命中即整组携带。
            group_signals |= set(pre_u.get("signals") or [])
            ev_unit_errors = sum(1 for e in ev_unit if e.get("exit_code") != 0)
            _judge_log(
                "classify", unit=one_unit, route=pre_u["route"],
                signals=pre_u.get("signals"), artifact_only=pre_u.get("artifact_only"),
                sentinel=pre_u.get("sentinel"), probes=len(ev_unit),
                errors=ev_unit_errors,
            )
            print(
                f"  [初审] {one_unit} → {pre_u['route']}"
                f"（probes={len(ev_unit)} errors={ev_unit_errors}"
                f" signals={pre_u.get('signals') or '-'}"
                f"{' artifact-only' if pre_u.get('artifact_only') else ''}"
                f"{' sentinel' if pre_u.get('sentinel') else ''}）"
            )
            if pre_u["route"] == "auto_clean":
                auto_units.append(one_unit)
                auto_routes[one_unit] = pre_u
            else:
                pre = pre_u  # 任一无辜单元不平凡 → 整组按该单元的信号送审
        pre["signals"] = sorted(group_signals)
        if len(auto_units) == len(claim.unit_ids):
            # 机器初审直接关单（DOC-257 pre-screen）：静态平凡 + 动态全过，
            # print("hello") 类单元零模型回合。artifact-only 组记 not_applicable
            # 终态（不可探测单元不得以 unverified 永久重领烧电池）。
            # AI 兜底（dangerous 级）：命中风险 token 标签（shell-exec/code-exec/
            # deserialization/raw-input/sql-concat，含反哺）或执行语料的组即使
            # 电池全是伪影也不机器关单——零行为证据 ≠ 无缺陷，交 judge 静态复核。
            # unknown 级（仅非白名单调用）维持机器关单：把"非白名单"当"危险"
            # 会让兜底退化为全量送审（2026-11-05 审计结论）。
            all_artifact_only = all(
                auto_routes[u].get("artifact_only") for u in auto_units
            )
            if job.get("dangerous") and all_artifact_only:
                backstop_signals = sorted({
                    str(sig)
                    for route in auto_routes.values()
                    for sig in (route.get("signals") or [])
                })
                print(
                    f"  [初审] {unit_group[0]} 组为 dangerous 级"
                    f"（signals={backstop_signals or '-'}）且仅伪影证据"
                    " → 送 AI 静态兜底复核（不机器关单）"
                )
                _judge_log(
                    "ai_backstop", unit=unit_group[0],
                    route="judge", signals=backstop_signals,
                    grade="dangerous",
                    artifact_only=True, sentinel=False, probes=len(evidence),
                    errors=sum(1 for e in evidence if e.get("exit_code") != 0),
                )
                job["backstop_signals"] = backstop_signals
            else:
                _register_battery_receipts(
                    supervisor, worker_id, claim, evidence, fingerprint,
                )
                payload = judge_pipeline.checkpoint_payload_from_verdict(
                    {"worker_id": worker_id, "unit_ids": list(claim.unit_ids)},
                    {"verdict": "clean", "findings": [],
                     "artifact_only": all_artifact_only}, evidence, None,
                )
                supervisor.submit_checkpoint(
                    worker_id,
                    checkpoint_id=payload["checkpoint_id"],
                    coverage=payload["coverage"], evidence=payload["evidence"],
                    notes={u: "auto-clean: static trivial + dynamic pass"
                              " (DOC-257 pre-screen)"
                          for u in claim.unit_ids},
                    life_delta=0,
                )
                auto_cleaned += len(claim.unit_ids)
                continue
        unit = unit_group[0]
        package = judge_pipeline.build_package(unit, root, evidence)
        if package is None:
            package = {"schema_version": 1, "unit_id": unit, "file": "",
                       "symbol": "", "source": "", "observations": []}
        package["unit_group"] = list(claim.unit_ids)
        package["static_signals"] = pre["signals"]
        if job.get("backstop_signals"):
            # AI 兜底包必须携带风险上下文：judge 要知道为什么电池全伪影
            # 还被送来（dangerous 级命中了哪些标签），否则静态复核无的放矢。
            merged_signals = sorted(set(pre["signals"]) | set(job["backstop_signals"]))
            package["static_signals"] = merged_signals
            package["risk_backstop"] = {
                "grade": "dangerous",
                "signals": merged_signals,
                "reason": "电池证据全为伪影但源码命中风险 token 标签，"
                          "按 AI 兜底契约静态复核",
            }
        if pre.get("machine_flag"):
            package["machine_flag"] = pre["machine_flag"]
        package["_claim"] = {
            "worker_id": worker_id,
            "lease_id": claim.lease_id,
            "execution_id": claim.execution_id,
            "artifact_root": claim.artifact_root,
            "unit_ids": list(claim.unit_ids),
        }
        packages.append(package)
        if len(packages) >= max(1, count):
            break
    # 电池取证可能连续跑 90-110s+：写包前再续一次，避免长批次把会话心跳
    # 推到 600s 超时边缘（判读空窗的保活由 session-watchdog 负责）。
    _heartbeat_session_runtime()
    out = _judge_dir() / f"packages-{int(time.time())}.json"
    out.write_text(json.dumps(packages, ensure_ascii=False, indent=1), encoding="utf-8")
    battery_ms = round((time.time() - started) * 1000)
    budget = getattr(state, "budget", None)
    capacity = getattr(budget, "max_concurrency", None) if budget else None
    print(
        f"[judge] 已预占 {len(packages) + auto_cleaned} 单元"
        f"（机器初审直接关单 {auto_cleaned} 个，判读 {len(packages)} 个；"
        f"并发容量={capacity or 'auto'}），电池取证 {battery_ms}ms → {out}"
    )
    _judge_log("collect_summary", claimed=len(packages) + auto_cleaned,
               auto_cleaned=auto_cleaned, packages=len(packages),
               battery_ms=battery_ms, packages_file=str(out),
               claim_all=claim_all)
    for index, package in enumerate(packages, 1):
        prompt = judge_pipeline.package_prompt(package)
        print(f"\n----- [{index}/{len(packages)}] {package['unit_id']} -----")
        print(prompt)
    print(
        "\n[judge] 派发：把上述每个判读包提示词并发交给 judge 子代理"
        "（一回合出裁决 JSON，不给协议工具）。"
        "收齐后把各裁决 JSON 合并成数组写入一个文件，执行："
        "bugx engine judge --settle <verdicts.json>"
    )
    return 0


def _merge_fingerprint_variants(state: Any, findings: list[dict[str, Any]]) -> int:
    """L7：同一漏洞在跨批次/跨单元产生不同指纹时，按证据行重叠归并到主指纹。

    实测：同一 SQL 注入被 poc_sqli.main 与 users.find_user_by_name 各报一次，
    指纹 slug 不同（sql-injection-fstring-concat vs sqli-fstring-concat），
    导致重复计命。判据用 (path, line) 重叠而非字符串相似度——确定性且不误并。

    F-RSI-20261110-019 误并向修复：同 (path, line) 重叠只是**必要条件**——
    六假说探针 C 实测同点独立缺陷（SQL 注入 vs XSS 恰好同文件同行）会被
    无条件归并=丢 finding。补充**slug 语义词重叠**条件：两个指纹的最后一段
    短 slug 按 `-` 分词后必须共享至少一个核心 token（≥3 字符），同缺陷变体
    （sql-injection / sqli-injection 共享 sql+injection）仍归并，异类缺陷
    （sql-injection vs xss-reflected 无共享词）不再误并。
    """
    def ev_keys(finding: dict[str, Any]) -> set[tuple[str, int]]:
        # F-RSI-20261110-019 修漏并向：路径 os.path.normpath 归一化——
        # "./src/db.py" 与 "src/db.py" 是同一文件（别名不归一=同缺陷
        # 重复计命，六假说探针 A/B 实锤）。绝对路径不与相对路径合并
        # （无法可靠判定同文件，保守不归并——宁可漏不误并）。
        out = set()
        for item in finding.get("evidence") or []:
            if isinstance(item, dict) and item.get("path"):
                line = item.get("line")
                if isinstance(line, int):
                    path = os.path.normpath(str(item["path"]))
                    if not path.startswith("..") and not os.path.isabs(path):
                        out.add((path, line))
        return out

    def slug_tokens(fingerprint: str) -> set[str]:
        """指纹最后一段短 slug 的语义词集合（≥3 字符；过滤通用词）。

        F-RSI-20261110-019 v2：通用词表补 app/web/ui/api/lib/util——这些词
        在骨架型 slug（app-crash-loop / api-key-leak / web-socket-timeout）
        里精确共享会造成「不同缺陷同词」误并，与 src/core/py 同性质。
        """
        slug = fingerprint.rsplit("::", 1)[-1]
        generic = {"src", "core", "py", "test", "tests", "main", "module",
                   "app", "web", "ui", "api", "lib", "util"}
        return {
            tok.lower() for tok in re.split(r"[-_]", slug)
            if len(tok) >= 3 and tok.lower() not in generic
        }

    def tokens_related(t1: set[str], t2: set[str]) -> bool:
        """F-RSI-20261110-019 v2 误并向修复：判据从「任意前缀对」收紧为
        「精确共享 token」或「≥2 个前缀关系 token 对」。

        - 精确共享：同缺陷变体几乎必然共享缺陷名词（injection/traversal/
          fstring）——sql-injection vs sqli-injection 精确共享 injection。
        - ≥2 前缀对：纯缩写变体（path-traversal-read vs pth-traversal-write
          的 pth/path + traversal）仍归并。
        - 单一 3 字符前缀对不再归并：sqlite/sql、auth/author、eval/evaluator
          是**不同缺陷**共享字母偶然前缀（红探针 A1-A3 实锤误并）。
        """
        if t1 & t2:
            return True
        prefix_pairs = sum(
            1 for a in t1 for b in t2
            if a.startswith(b) or b.startswith(a)
        )
        return prefix_pairs >= 2

    merged = 0
    existing = [
        (str(f.get("fingerprint") or ""), ev_keys(f))
        for f in (getattr(state, "findings", None) or [])
        if f.get("fingerprint")
    ]
    for finding in findings:
        mine = ev_keys(finding)
        if not mine:
            continue
        mine_tokens = slug_tokens(str(finding.get("fingerprint") or ""))
        for fp, theirs in existing:
            if not fp or fp == finding.get("fingerprint") or not (mine & theirs):
                continue
            # 语义词重叠才归并：同 (path,line) 但语义无关的独立缺陷不并
            if tokens_related(mine_tokens, slug_tokens(fp)):
                finding["fingerprint"] = fp  # 归并到既有主指纹（同 key 即去重）
                merged += 1
                break
    return merged


def _roundup_package(slug: str, judge_dir: Path) -> dict[str, Any] | None:
    """取该单元最新的 roundup 增广包（F-RSI-20261115-120）。

    无 round_no 的历史包不参与一跳判定（视为历史数据跳过）；同 slug 多包
    时取目录时间戳最新的一个。目录不可读或解析失败返回 None。"""
    best: tuple[float, Path] | None = None
    for p in judge_dir.glob(f"roundup-*/{slug}.json"):
        try:
            ts = float(p.parent.name.split("-", 1)[1])
        except (IndexError, ValueError):
            ts = p.stat().st_mtime
        if best is None or ts > best[0]:
            best = (ts, p)
    if best is None:
        return None
    try:
        return json.loads(best[1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def settle(verdicts_path: Path) -> int:
    """裁决收口：复现实跑取证 + 机械 checkpoint。"""
    root = resolve_project_root()
    _heartbeat_session_runtime()
    supervisor = audit_supervisor.Supervisor(root, state_path=supervisor_state_path())
    raw = json.loads(Path(verdicts_path).read_text(encoding="utf-8"))
    verdicts = raw if isinstance(raw, list) else [raw]
    feedback = judge_pipeline.harvest_feedback(
        [v for v in verdicts if isinstance(v, dict)],
        resolve_project_root() / ".bugx",
    )
    state = supervisor.status()
    fingerprint = state.target_fingerprint or supervisor.target_fingerprint
    accepted = rejected = skipped = duplicates = 0
    # F-RSI-20261112-079：无合法 verdict 条目时旧实现返回 rc=0（accepted=0
    # rejected=0 的「假成功」）——输入垃圾文件与全部成功不可区分，宿主会
    # 把结账失败当完成。诚实 rc：零合法条目=结账未发生=rc 1。
    if not any(
        isinstance(v, Mapping) and v.get("unit_id") for v in verdicts
    ):
        print(f"[judge] ✗ {verdicts_path} 内没有可结算的 verdict 条目（缺 unit_id 或非对象），拒绝假成功")
        return 1
    for verdict in verdicts:
        if not isinstance(verdict, Mapping) or not verdict.get("unit_id"):
            continue
        unit_id = str(verdict["unit_id"])
        claim_state = next(
            (c for c in state.claims.values()
             if unit_id in (c.unit_ids or []) and c.state == "active"),
            None,
        )
        if claim_state is None:
            # F-RSI-20261110-013：多单元 claim 的首个 verdict 已把 claim 推到
            # "submitted"——同 claim 其余单元的 verdict 走追加通道落账，
            # 不能因 claim 非 active 而跳过（单元会僵死在已探针未裁决）。
            # F-RSI-20261110-015：worker 前缀限制移除——dsh 等宿主原生 worker
            # （dsh-wN）提交后同单元的 verdict 同样走追加通道，前缀过滤会把
            # 非 judge 命名的原生 claim 排除在外。
            claim_state = next(
                (c for c in state.claims.values()
                 if unit_id in (c.unit_ids or []) and c.state == "submitted"),
                None,
            )
        if claim_state is None:
            # 2026-12-05 tokcaddy W28：无 active/submitted claim 的裁决不能
            # 静默丢弃。旧实现只打印一行 skip，settle 仍返回 rc=0，宿主看到
            # 「8 条 clean 裁决 + 成功退出」就误以为已结算（实际 accepted=0，
            # 单元仍 pending）。这里区分两种场景：
            #   - 单元已 covered/verified/passed：重复裁决（幂等 no-op）；
            #   - 其余：裁决确实未落账 → 记 settle_skipped 并让 rc=1，宿主
            #     必须重收/重判，绝不能把丢单当成功。
            coverage_status = str((state.coverage or {}).get(unit_id) or "pending")
            if coverage_status in {"covered", "verified", "passed"}:
                duplicates += 1
                print(f"[judge] ↺ {unit_id} 已覆盖（{coverage_status}），重复裁决按幂等跳过")
                _judge_log("settle_duplicate", unit=unit_id, coverage=coverage_status)
            else:
                skipped += 1
                print(
                    f"[judge] ✗ {unit_id} 裁决未结算：无 active/submitted judge claim"
                    f"（单元状态 {coverage_status}，claim 可能已被预占/过期）"
                )
                _judge_log("settle_skipped", unit=unit_id,
                           reason="no_active_claim", coverage=coverage_status)
            continue
        worker_id = claim_state.worker_id
        battery_evidence = _battery_evidence_for(root, claim_state)
        requests = verdict.get("probe_requests")
        slug_u = judge_pipeline.unit_parts(unit_id)[0].replace("/", "_") or "unit"
        current_round = int(getattr(state, "round_no", 1) or 1)
        # F-RSI-20261115-120：一跳上限绑定当前轮（用户裁决 2026-11-15：每轮
        # 全量重测，上轮忽视细节轮间必须可再探）——旧实现 glob 全部历史
        # roundup 目录使禁令跨轮永续。轮内仍保持一跳（防 judge 反复要探针失控）。
        round_pkg = _roundup_package(slug_u, _judge_dir())
        if (round_pkg is not None
                and int(round_pkg.get("round_no") or 0) == current_round):
            requests = None  # 本轮已定向探针过，禁止本轮内二跳
            print(f"[judge] ⛔ {unit_id} 本轮已定向探针过（一跳上限），剥除重复探针请求")
            _judge_log("hop_cap_stripped", unit=unit_id, round_no=current_round)
        if (verdict.get("verdict") == "insufficient_data"
                and requests and not verdict.get("probe_round")):
            # 定向探针一跳：宿主执行 judge 指定的探针，把增广证据打包回给
            # judge 复审；本单元本轮暂不结算（避免 insufficient 冒充覆盖）。
            probe_evidence = judge_pipeline.run_probe_requests(
                root, unit_id, root / claim_state.artifact_root,
                claim_state.lease_id, claim_state.execution_id,
                worker_id, state.run_id,
                state.target_fingerprint or supervisor.target_fingerprint,
                requests,
                round_no=int(getattr(claim_state, "round_no", 1) or 1),
            )
            if probe_evidence:
                augmented = judge_pipeline.build_package(
                    unit_id, root, battery_evidence + probe_evidence)
                if augmented is not None:
                    augmented["probe_round"] = 1
                    augmented["round_no"] = current_round  # F-RSI-20261115-120：一跳判定按轮
                    augmented["_claim"] = {
                        "worker_id": worker_id,
                        "lease_id": claim_state.lease_id,
                        "execution_id": claim_state.execution_id,
                        "artifact_root": claim_state.artifact_root,
                        "unit_ids": list(claim_state.unit_ids),
                    }
                    out_dir = _judge_dir() / f"roundup-{int(time.time())}"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    slug = judge_pipeline.unit_parts(unit_id)[0].replace("/", "_") or "unit"
                    (out_dir / f"{slug}.json").write_text(
                        json.dumps(augmented, ensure_ascii=False, indent=1),
                        encoding="utf-8")
                    print(f"[judge] ↻ {unit_id} 定向探针 {len(probe_evidence)} 条已取证，"
                          f"增广包 → {out_dir}（待复审）")
                    continue
        reproduction = None
        for item in (verdict.get("findings") or []):
            if isinstance(item, Mapping) and item.get("reproduction"):
                reproduction = judge_pipeline.execute_reproduction(
                    root, str(item["reproduction"]),
                    root / claim_state.artifact_root,
                    claim_state.lease_id, claim_state.execution_id,
                    worker_id, state.run_id, fingerprint,
                    round_no=int(getattr(claim_state, "round_no", 1) or 1),
                )
                if reproduction is not None:
                    break
        if reproduction is not None:
            # 复现证据与电池证据同源登记：checkpoint 校验要求 passed 证据的
            # execution receipt 必须先由当前 claim 在当前目标下登记。复现以 0
            # 退出（靠输出而非断言示证）时是 passed 证据，此前漏登记，整条
            # 裁决在结算处被拒（2026-12-06 云端判读联调实测）。
            _register_battery_receipts(supervisor, worker_id, claim_state, [reproduction], fingerprint)
        payload = judge_pipeline.checkpoint_payload_from_verdict(
            {"worker_id": worker_id, "unit_ids": list(claim_state.unit_ids),
             "primary_unit": unit_id},
            verdict, battery_evidence, reproduction,
        )
        if payload is None:
            # F-RSI-20261112-079：防御分支（上游唯一 None 条件=unit_ids 空，
            # 与 claim_state 命中条件互斥，常态不可达）——保留兜底但 id 必须
            # 与正常路径同构含 uuid 段，防止同 worker 多次 blocked 撞
            # checkpoint 幂等分支的「payload 不一致拒绝重放」。
            print(f"[judge] {unit_id}：无可绑定证据，标 blocked")
            supervisor.submit_checkpoint(
                worker_id,
                checkpoint_id=f"judge-{worker_id}-blocked-{uuid.uuid4().hex[:8]}",
                coverage={unit_id: "blocked"},
                notes={unit_id: "judge battery produced no bindable evidence"},
            )
            rejected += 1
            continue
        merged_n = 0
        if payload["findings"]:
            merged_n = _merge_fingerprint_variants(state, payload["findings"])
            if merged_n:
                print(f"[judge] ↺ {unit_id}: {merged_n} 条指纹变体归并到既有主指纹")
        verdict_started = time.time()
        try:
            _register_battery_receipts(
                supervisor, worker_id, claim_state, battery_evidence, fingerprint,
            )
            supervisor.submit_checkpoint(
                worker_id,
                checkpoint_id=payload["checkpoint_id"],
                coverage=payload["coverage"],
                evidence=payload["evidence"],
                findings=payload["findings"],
                life_delta=0,
                append_verdict=True,
            )
            accepted += 1
            bugs = len(payload["findings"])
            elapsed_ms = round((time.time() - verdict_started) * 1000)
            print(f"[judge] ✓ {unit_id} verdict={verdict.get('verdict')} "
                  f"findings={bugs} {elapsed_ms}ms")
            _judge_log("settle_ok", unit=unit_id, verdict=verdict.get("verdict"),
                       findings=bugs, merged=merged_n if payload["findings"] else 0,
                       elapsed_ms=elapsed_ms)
        except audit_supervisor.SupervisorError as exc:
            print(f"[judge] ✗ {unit_id}: {exc}")
            rejected += 1
    print(
        f"[judge] 收口完成：accepted={accepted} rejected={rejected} "
        f"skipped={skipped} duplicates={duplicates}"
    )
    print(
        "[judge] 规则反哺：risk_tokens+" + str(feedback.get("risk_tokens", 0))
        + " safe_calls候选+" + str(feedback.get("safe_calls_new", 0))
        + " artifact候选+" + str(feedback.get("artifact_markers_new", 0))
        + " 晋升=" + str(feedback.get("promoted", 0))
        + " 拒收=" + str(feedback.get("rejected", 0))
    )
    _judge_log("settle_summary", accepted=accepted, rejected=rejected,
               skipped=skipped, duplicates=duplicates, feedback=feedback)
    # 未落账的裁决必须让宿主看见失败：rc=0 只代表「所有合法裁决都已结算」。
    return 0 if rejected == 0 and skipped == 0 else 1


def _battery_evidence_for(root: Path, claim: Any) -> list[dict[str, Any]]:
    """从 claim 的 artifact_root 重读电池 evidence（settle 收口用）。

    每条证据的 ``evidence_kind`` 必须原样带回：``_is_coverage_evidence`` 只认
    behavioral/compile。2026-11-29（5a3943e2）给晋升闸门加了 evidence_kind
    判定却没同步本函数，此后判读路径的 clean 裁决一律落 unverified（tokcaddy
    实测 356 条 clean 全部如此）。缺字段的旧产物回 None → fail-closed。
    """
    evidence: list[dict[str, Any]] = []
    artifact_root = root / claim.artifact_root
    for path in sorted(artifact_root.glob("probe-*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rel = path.relative_to(root).as_posix()
        import hashlib
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        status = "passed" if record.get("exit_code") == 0 else "error"
        evidence.append({
            "_unit_id": str(record.get("unit_id") or ""),
            "evidence_kind": str(record.get("evidence_kind") or "") or None,
            "command": record.get("command") or " ".join(record.get("argv") or []),
            "exit_code": int(record.get("exit_code") or 0),
            "artifact_path": rel,
            "artifact_sha256": sha,
            "target_fingerprint": record.get("target_fingerprint") or "",
            "timestamp": record.get("timestamp") or time.time(),
            "worker_id": claim.worker_id,
            "run_id": record.get("run_id") or "",
            "round_no": int(getattr(claim, "round_no", 1) or 1),
            "lease_id": claim.lease_id,
            "status": status,
            "execution_receipt": {
                "schema_version": 1,
                "execution_id": claim.execution_id,
                "worker_id": claim.worker_id,
                "lease_id": claim.lease_id,
                "command": record.get("command") or "",
                "exit_code": int(record.get("exit_code") or 0),
                "artifact_path": rel,
                "artifact_sha256": sha,
                "status": status,
            },
        })
    return evidence


def settle_dir(path: Path) -> int:
    """收割目录下全部 *.json 裁决文件并统一收口（judge 自写 verdict 专用）。"""
    import glob
    files = sorted(Path(path).glob("*.json"))
    if not files:
        print(f"[judge] {path} 下没有裁决文件")
        return 1
    verdicts: list[dict[str, Any]] = []
    skipped_no_verdict: list[str] = []
    for file in files:
        data: dict[str, Any] | list[dict[str, Any]] | None = None
        try:
            raw = file.read_text(encoding="utf-8")
        except OSError:
            print(f"[judge] 跳过无法读取的裁决: {file.name}")
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            # judge 自写裁决常见裸控制字符——宽容复解析，避免静默跳过真裁决。
            try:
                data = json.loads(raw, strict=False)
            except ValueError:
                print(f"[judge] 跳过无法解析的裁决: {file.name}")
                continue
        if data is None:
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            # PE-20261109-003：目录收割只认显式 verdict 字段。带 unit_id 但缺
            # verdict 的 JSON 是判读包/包片段等噪声——此前 parse_verdict 会把
            # 缺省裁决兜成 insufficient_data 并按 0 findings 关单，目录里残留
            # 的陈旧包按文件序先消费就抢走真裁决的单元（实测 bugx-audit-zcode
            # 2026-11-09：/tmp 复用目录致 5 单元被错误关单 + 同轮围栏卡死）。
            if isinstance(entry, dict) and entry.get("unit_id"):
                if not entry.get("verdict"):
                    skipped_no_verdict.append(str(entry.get("unit_id")))
                    continue
                verdicts.append(judge_pipeline.parse_verdict(
                    json.dumps(entry, ensure_ascii=False), entry["unit_id"]))
            elif isinstance(entry, dict) and not entry.get("verdict"):
                skipped_no_verdict.append(file.name)
    merged = _judge_dir() / f"verdicts-{int(time.time())}.json"
    merged.write_text(json.dumps(verdicts, ensure_ascii=False), encoding="utf-8")
    print(f"[judge] 收割 {len(verdicts)} 份裁决 → {merged}")
    if skipped_no_verdict:
        print(f"[judge] 跳过缺 verdict 字段的非裁决文件 {len(skipped_no_verdict)} 个"
              f"（判读包/噪声不参与关单）: {', '.join(skipped_no_verdict[:6])}")
    _judge_log("settle_dir", files=[f.name for f in files], verdicts=len(verdicts),
               skipped_no_verdict=len(skipped_no_verdict), merged=str(merged))
    result = settle(merged)
    processed = Path(path) / "processed"
    processed.mkdir(exist_ok=True)
    for file in files:
        try:
            file.rename(processed / file.name)
        except OSError:
            pass
    return result


def main(argv: list[str]) -> int:
    if argv and argv[0] in _RELAY_ENTRY_FLAGS:
        # 云端判读中继与模型校准（DOC-021 设计项 10/13）自成模块；入口仍在这里，
        # 外层 round_orchestrator 对 judge 之后的参数原样透传。
        from core.launch_phases import judge_relay

        return judge_relay.main(argv)
    if "--settle-dir" in argv:
        index = argv.index("--settle-dir")
        if index + 1 >= len(argv):
            print("用法：bugx engine judge --settle-dir <dir>")
            return 2
        return settle_dir(Path(argv[index + 1]))
    claim_all = "--all" in argv
    if "--settle" in argv:
        index = argv.index("--settle")
        if index + 1 >= len(argv):
            print("用法：bugx engine judge --settle <verdicts.json>")
            return 2
        return settle(Path(argv[index + 1]))
    lang_wait: float | None = None
    if "--lang-wait" in argv:
        index = argv.index("--lang-wait")
        if index + 1 >= len(argv):
            print("用法：bugx engine judge --lang-wait <秒数>")
            return 2
        try:
            lang_wait = max(0.0, min(_LANG_WAIT_MAX_SECONDS, float(argv[index + 1])))
        except ValueError:
            print(f"用法：bugx engine judge --lang-wait <秒数>（收到 {argv[index + 1]!r}）")
            return 2
        argv = argv[:index] + argv[index + 2:]
    count = 8
    for item in argv:
        if str(item).isdigit():
            count = int(item)
    return collect(count, claim_all=claim_all, lang_wait=lang_wait)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
