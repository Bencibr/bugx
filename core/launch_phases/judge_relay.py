#!/usr/bin/env python3
"""judge_relay.py — 云端判读中继（DOC-021 设计项 10、12、13 与回执记账）。

宿主确定性完成：读 ``collect`` 产出的判读包 → 出网视图（剥离 ``_claim``、脱敏
本机路径、敏感扫描）→ 经服务端判读中继交给第三方模型 → 裁决回本地解析 →
汇总写出裁决文件并提示 ``bugx engine judge --settle``。结算与复现实跑不变；
解析与结算都在设备端，服务端不复制解析逻辑。

三条硬门，任何一条不过都不发请求或不结算：

1. 源码出网同意（三态，未表态即拒绝）且未被设备策略硬禁止；
2. 出网视图不得残留本机路径，不得命中敏感信息规则（命中即拒绝该包）；
3. 回执里的模型必须在已校准集合内，否则拒绝结算。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from core.cloud_sync import consent
from core.cloud_sync.cloud_client import CloudClient
from core.cloud_sync.sensitive_filter import iter_record_strings, scan_sensitive_text
from core.governance.secret_redactor import find_unredacted_secrets
from core.launch_phases.common import resolve_project_root
from core.planning import judge_pipeline

# 服务端模型通道的默认超时是 90s；客户端必须比它长，否则客户端先断、服务端仍在花钱。
RELAY_TIMEOUT_SECONDS = 180.0
# 超时与上游失败以判读包摘要为幂等键重试：首次之外至多再试 2 次。
RELAY_MAX_ATTEMPTS = 3
# 服务端对该端点严格限流（每 IP 每分钟 15 次）：两次请求的起步间隔留出余量。
RELAY_MIN_INTERVAL_SECONDS = 4.5
RELAY_RATE_LIMIT_WAIT_SECONDS = 20.0
RELAY_BUSY_WAIT_SECONDS = 5.0
RELAY_RETRY_WAIT_SECONDS = 2.0
# 回执 token 折算 Supervisor 成本预算的单位：1 token = 1 cost unit。
COST_UNIT_PER_TOKEN = 1.0

DEFAULT_MIN_AGREEMENT = 0.90
DEFAULT_MAX_MISS_RATE = 0.05
DEFAULT_MIN_SAMPLES = 20
DEFAULT_MIN_BUG_SAMPLES = 5

CALIBRATION_ENV = "BUGX_JUDGE_CALIBRATION"

RC_OK = 0
RC_UNSETTLED = 2  # 存在未裁决的判读包，可重试
RC_DENIED = 3  # 源码出网未获同意或被设备策略硬禁止，零出网

# 这些失败对后续判读包同样成立：出现即停止上传，余下判读包记为未裁决。
_ABORT_STATUSES = frozenset({"quota_exhausted", "auth", "endpoint_missing", "no_active_channel"})
_PERMANENT_REASONS = frozenset(
    {"request_invalid", "request_id_reused", "prompt_too_large", "body_too_large", "malformed_json"}
)


# --- 出网视图 -----------------------------------------------------------------

# 绝对路径 token：POSIX 形式与 Windows 盘符形式。
_PATH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_.\-/])(?:/[A-Za-z0-9._@+\-]+)+/?"
    r"|(?<![A-Za-z0-9_\-.])(?:[A-Za-z]:(?:[\\/][A-Za-z0-9._@+\-]+)+[\\/]?)"
)


def local_path_markers(package: Mapping[str, Any], *, project_root: Path) -> list[tuple[str, str]]:
    """本机根目录（规范化后的真实路径）→ 占位符；证据根在最前，命中即止。"""
    claim = package.get("_claim") if isinstance(package.get("_claim"), Mapping) else {}
    markers: dict[str, str] = {}
    for raw, marker in (
        (str(claim.get("artifact_root") or ""), "<evidence-root>"),
        (str(project_root), "<project-root>"),
        (str(Path.home()), "<home>"),
    ):
        prefix = raw.strip().rstrip("/\\")
        if len(prefix) < 4:
            # 过短的根（如 "/"、"C:"）不作为本机根，否则会把正常文本吃掉。
            continue
        try:
            real = os.path.realpath(prefix)
        except OSError:
            continue
        markers.setdefault(real.rstrip("/\\"), marker)
    return sorted(markers.items(), key=lambda item: len(item[0]), reverse=True)


class _PathScrubber:
    """把指向本机根目录（或其子路径）的路径 token 换成占位符。

    按规范化后的真实路径做包含判断，所以 ``/var`` 与 ``/private/var`` 这类
    符号链接的两种写法都会被识别。
    """

    def __init__(self, markers: list[tuple[str, str]]) -> None:
        self.markers = markers
        self._real: dict[str, str] = {}

    def _match(self, token: str) -> tuple[str, str] | None:
        probe = token.rstrip("/\\")
        while len(probe) > 3:
            real = self._real.get(probe)
            if real is None:
                real = os.path.realpath(probe)
                self._real[probe] = real
            for root, marker in self.markers:
                if real == root:
                    return probe, marker
            cut = max(probe.rfind("/"), probe.rfind("\\"))
            if cut <= 0:
                return None
            probe = probe[:cut]
        return None

    def scrub(self, text: str) -> str:
        def replace(match: "re.Match[str]") -> str:
            token = match.group(0)
            hit = self._match(token)
            if hit is None:
                return token
            root, marker = hit
            return marker + token[len(root):]

        return _PATH_TOKEN.sub(replace, text)

    def leaked(self, text: str) -> list[str]:
        return [match.group(0) for match in _PATH_TOKEN.finditer(text) if self._match(match.group(0))]


def egress_view(package: Mapping[str, Any], *, project_root: Path) -> dict[str, Any]:
    """出网视图：剥离 ``_claim``，把指向本机根目录的路径换成占位符。"""
    scrubber = _PathScrubber(local_path_markers(package, project_root=project_root))

    def scrub(value: Any) -> Any:
        if isinstance(value, str):
            return scrubber.scrub(value)
        if isinstance(value, Mapping):
            return {str(key): scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [scrub(item) for item in value]
        return value

    return scrub({str(key): item for key, item in package.items() if key != "_claim"})


def scan_egress_secrets(view: Mapping[str, Any]) -> set[str]:
    """出网敏感扫描，策略恒为阻断：三规则之外再扫真凭据形状（sk-/JWT/DSN 等）。"""
    hits: set[str] = set()
    for text in iter_record_strings(view):
        hits.update(scan_sensitive_text(text, field="judge_package"))
        if find_unredacted_secrets(text):
            hits.add("secret_shape")
    return hits


def leaked_local_paths(text: str, package: Mapping[str, Any], *, project_root: Path) -> list[str]:
    """物理级校验：文本里是否仍有指向本机根目录的路径。"""
    return _PathScrubber(local_path_markers(package, project_root=project_root)).leaked(text)


def package_digest(view: Mapping[str, Any]) -> str:
    """出网视图的 SHA-256；同时是幂等键（同一判读包重试时 key 不变）。"""
    canonical = json.dumps(view, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --- 回执流水与预算记账 -------------------------------------------------------


class ReceiptLedger:
    """项目级云端判读回执流水（JSONL），是预算记账的对账依据。

    每份回执一行，``charged=False`` 表示尚未计入预算。无法解析的行原样保留，
    不参与对账也不被改写。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _lines(self) -> list[str]:
        if not self.path.is_file():
            return []
        return self.path.read_text(encoding="utf-8").splitlines()

    def _records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for line in self._lines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("receipt_uid"):
                records.append(record)
        return records

    def append(self, record: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def pending(self) -> list[dict[str, Any]]:
        return [record for record in self._records() if not record.get("charged")]

    def mark_charged(self, charge_id: str, uids: list[str]) -> None:
        wanted = set(uids)
        lines: list[str] = []
        for line in self._lines():
            try:
                record = json.loads(line)
            except ValueError:
                lines.append(line)
                continue
            if isinstance(record, dict) and record.get("receipt_uid") in wanted:
                record["charged"] = True
                record["charge_id"] = charge_id
                record["charge_cost_units"] = (
                    0.0 if record.get("replayed") else float(record.get("total_tokens") or 0) * COST_UNIT_PER_TOKEN
                )
                line = json.dumps(record, ensure_ascii=False)
            lines.append(line)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def totals(self) -> dict[str, Any]:
        records = self._records()
        billable = [record for record in records if not record.get("replayed")]
        return {
            "receipts": len(records),
            "billable": len(billable),
            "charged": sum(1 for record in records if record.get("charged")),
            "total_tokens": sum(int(record.get("total_tokens") or 0) for record in billable),
            "charged_cost_units": sum(float(record.get("charge_cost_units") or 0) for record in records),
            "missing_usage": sum(1 for record in billable if not int(record.get("total_tokens") or 0)),
        }


def _default_supervisor_factory(root: Path | None) -> Callable[[], Any]:
    from core.launch_phases.common import supervisor_state_path
    from core.supervisor import audit_supervisor

    project_root = root or resolve_project_root()

    def build() -> Any:
        return audit_supervisor.Supervisor(project_root, state_path=supervisor_state_path())

    return build


def charge_pending_receipts(
    ledger: ReceiptLedger,
    *,
    root: Path | None = None,
    supervisor_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """把未入账回执的 token 用量计入 Supervisor 成本预算，并把流水标记为已入账。

    只记非重放回执（重放不产生新的模型支出）。入账失败时流水保持未入账，
    下一次中继补记，支出不会被静默丢弃。
    """
    pending = ledger.pending()
    billable = [record for record in pending if not record.get("replayed")]
    cost_units = sum(float(record.get("total_tokens") or 0) for record in billable) * COST_UNIT_PER_TOKEN
    charge_id = uuid.uuid4().hex[:12]
    if cost_units > 0:
        factory = supervisor_factory or _default_supervisor_factory(root)
        factory().record_external_cost(
            cost_units=cost_units,
            source="judge_relay",
            detail={"charge_id": charge_id, "receipts": len(billable), "ledger": str(ledger.path)},
        )
    ledger.mark_charged(charge_id, [str(record.get("receipt_uid")) for record in pending])
    return {"charge_id": charge_id, "receipts": len(pending), "billable": len(billable), "cost_units": cost_units}


# --- 已校准模型集合 -----------------------------------------------------------


def calibration_path() -> Path:
    base = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx")))
    return Path(os.environ.get(CALIBRATION_ENV, str(base / "judge-calibration.json"))).expanduser()


def model_key(provider: Any, model: Any) -> str:
    return f"{str(provider or '').strip().lower()}/{str(model or '').strip()}"


def load_calibration() -> dict[str, Any]:
    path = calibration_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}
    return data.get("models") if isinstance(data, dict) and isinstance(data.get("models"), dict) else {}


def is_calibrated(provider: Any, model: Any) -> bool:
    """损坏或缺失的校准集合一律视为空集（fail-closed）。"""
    return model_key(provider, model) in load_calibration()


def save_calibration(models: Mapping[str, Any]) -> None:
    path = calibration_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"models": models}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# --- 中继会话 -----------------------------------------------------------------


def _reason_of(data: Mapping[str, Any]) -> str:
    error = data.get("error")
    if isinstance(error, Mapping):
        return str(error.get("reason") or "")
    if isinstance(error, str) and error:
        return error  # 限流中间件返回 "RATE_LIMITED"
    return str(data.get("code") or "")


def _classify_failure(status: int | None, data: Mapping[str, Any]) -> tuple[str, bool]:
    """把一次失败请求归为 (失败标识, 是否可重试)。"""
    reason = _reason_of(data) if isinstance(data, Mapping) else ""
    if status is None:
        return ("bad_response" if reason == "SYNC_INVALID_RESPONSE" else "network_unavailable"), True
    if status == 404:
        return "endpoint_missing", False
    if status in (401, 403):
        return "auth", False
    if reason == "no_active_channel":
        return "no_active_channel", False
    if status == 429:
        if reason == "judge_quota_exceeded":
            return "quota_exhausted", False
        return ("judge_busy" if reason == "judge_busy" else "rate_limited"), True
    if status == 408 or status >= 500:
        return f"upstream_failed:{reason or status}", True
    return f"rejected:{reason or status}", False


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@dataclass
class RelayOutcome:
    unit_id: str
    # ok / invalid_json / model_not_calibrated / sensitive_hit:<类别> / local_path_leak /
    # rejected:<reason> / upstream_failed:<...> / quota_exhausted / auth / ...
    status: str
    verdict: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    abort: bool = False


class RelaySession:
    """一次中继会话：共享网络客户端、请求节拍与回执流水。"""

    def __init__(
        self,
        *,
        client: Any,
        ledger: ReceiptLedger,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        min_interval: float = RELAY_MIN_INTERVAL_SECONDS,
    ) -> None:
        self.client = client
        self.ledger = ledger
        self._sleep = sleep
        self._now = now
        self._min_interval = min_interval
        self._last_start: float | None = None
        self.sent = 0

    def _pace(self) -> None:
        if self._last_start is None:
            return
        wait = self._min_interval - (self._now() - self._last_start)
        if wait > 0:
            self._sleep(wait)

    def send(self, payload: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        """上传一个判读包，返回 (响应 data, 失败标识)；失败标识为 None 表示成功。"""
        for attempt in range(1, RELAY_MAX_ATTEMPTS + 1):
            self._pace()
            self._last_start = self._now()
            self.sent += 1
            res = self.client.relay_judge(dict(payload))
            status = getattr(res, "status", None)
            data = res.data if isinstance(getattr(res, "data", None), Mapping) else {}
            if getattr(res, "ok", False) and isinstance(data.get("data"), Mapping):
                return dict(data["data"]), None
            failure, retryable = _classify_failure(status, data)
            if not retryable or attempt >= RELAY_MAX_ATTEMPTS:
                return None, failure
            wait = {
                "rate_limited": RELAY_RATE_LIMIT_WAIT_SECONDS,
                "judge_busy": RELAY_BUSY_WAIT_SECONDS,
            }.get(failure, RELAY_RETRY_WAIT_SECONDS * attempt)
            self._sleep(wait)
        return None, "upstream_failed"

    def judge(self, package: Mapping[str, Any], *, project_root: Path, require_calibrated: bool = True) -> RelayOutcome:
        """把一个判读包交到云端并解析裁决。任何一道门不过都不发请求或不结算。"""
        unit_id = str(package.get("unit_id") or "")
        view = egress_view(package, project_root=project_root)
        hits = scan_egress_secrets(view)
        if hits:
            return RelayOutcome(unit_id, f"sensitive_hit:{','.join(sorted(hits))}")
        prompt = judge_pipeline.package_prompt(view)
        if leaked_local_paths(prompt, package, project_root=project_root):
            return RelayOutcome(unit_id, "local_path_leak")
        digest = package_digest(view)
        data, failure = self.send(
            {
                "request_id": digest,
                "package_digest": digest,
                "language": str(view.get("language") or "")[:32],
                "prompt": prompt,
            }
        )
        if data is None:
            return RelayOutcome(unit_id, str(failure), abort=str(failure) in _ABORT_STATUSES)

        source = data.get("receipt") if isinstance(data.get("receipt"), Mapping) else {}
        record: dict[str, Any] = {
            "receipt_uid": uuid.uuid4().hex,
            "ts": round(self._now(), 3),
            "unit_id": unit_id,
            "request_id": digest,
            "provider": str(source.get("provider") or ""),
            "model": str(source.get("model") or ""),
            "prompt_tokens": _int(source.get("prompt_tokens")),
            "completion_tokens": _int(source.get("completion_tokens")),
            "total_tokens": _int(source.get("total_tokens")),
            "latency_ms": _int(source.get("latency_ms")),
            "upstream_request_id": str(source.get("upstream_request_id") or ""),
            "replayed": bool(data.get("replayed")),
            "charged": False,
        }
        if require_calibrated and not is_calibrated(source.get("provider"), source.get("model")):
            outcome = RelayOutcome(
                unit_id, "model_not_calibrated", receipt=dict(source), abort=True,
            )
        else:
            parsed = judge_pipeline.parse_verdict(str(data.get("verdict_text") or ""), unit_id, strict=True)
            outcome = (
                RelayOutcome(unit_id, "ok", verdict=parsed, receipt=dict(source))
                if parsed is not None
                else RelayOutcome(unit_id, "invalid_json", receipt=dict(source))
            )
        record["outcome"] = outcome.status
        self.ledger.append(record)
        return outcome


# --- 中继入口 -----------------------------------------------------------------


def _default_heartbeat() -> Callable[[], None]:
    # judge_phase 在入口处才转入本模块；这里同样延迟导入，避免循环导入。
    from core.launch_phases import judge_phase

    return judge_phase._heartbeat_session_runtime


def _load_json_list(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _latest_packages_file(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    files = sorted(directory.glob("packages-*.json"), key=lambda item: item.stat().st_mtime)
    return files[-1] if files else None


def _consent_denied() -> int:
    try:
        consent.require_judge_egress()
    except consent.JudgeEgressDenied as exc:
        print(f"[judge-relay] ✗ {exc}")
        print("[judge-relay] 开启方式：bugx config set judge.source_egress true --acknowledge-source-egress")
        return RC_DENIED
    return RC_OK


def _describe(outcome: RelayOutcome) -> str:
    if outcome.verdict is not None:
        receipt = outcome.receipt or {}
        model = model_key(receipt.get("provider"), receipt.get("model"))
        return f"{outcome.verdict.get('verdict')}（{model}，{_int(receipt.get('total_tokens'))} token）"
    return f"未裁决（{outcome.status}）"


def relay(
    *,
    packages_file: Path | None = None,
    work_dir: Path | None = None,
    client: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    heartbeat: Callable[[], None] | None = None,
    charge: bool = True,
    supervisor_factory: Callable[[], Any] | None = None,
) -> int:
    """云端判读中继入口。全部判读包有裁决返回 0，存在未裁决返回 2，出网被拒返回 3。"""
    denied = _consent_denied()
    if denied:
        return denied
    root = resolve_project_root()
    (heartbeat or _default_heartbeat())()
    if work_dir is None:
        from core.launch_phases import judge_phase

        work_dir = judge_phase._judge_dir()
    directory = work_dir
    packages_path = Path(packages_file) if packages_file else _latest_packages_file(directory)
    packages = _load_json_list(packages_path) if packages_path else []
    if not packages:
        print(f"[judge-relay] ✗ 没有可中继的判读包（{packages_path or 'state/judge 下无 packages-*.json'}）；先执行 bugx engine judge")
        return 1

    ledger = ReceiptLedger(directory / "relay-receipts.jsonl")
    session = RelaySession(
        client=client or CloudClient(timeout=RELAY_TIMEOUT_SECONDS, retries=0),
        ledger=ledger,
        sleep=sleep,
        now=now,
    )
    outcomes: list[RelayOutcome] = []
    aborted = ""
    for index, package in enumerate(packages, 1):
        outcome = (
            RelayOutcome(str(package.get("unit_id") or ""), f"skipped:{aborted}")
            if aborted
            else session.judge(package, project_root=root)
        )
        outcomes.append(outcome)
        print(f"[judge-relay] [{index}/{len(packages)}] {outcome.unit_id} → {_describe(outcome)}")
        if outcome.abort and not aborted:
            aborted = outcome.status
            print(f"[judge-relay] ! {outcome.status}：停止上传余下判读包")
            if outcome.status == "model_not_calibrated":
                receipt = outcome.receipt or {}
                print(
                    "[judge-relay] 回执模型未校准，拒绝结算。先执行："
                    f"bugx engine judge --calibrate --model {model_key(receipt.get('provider'), receipt.get('model'))}"
                )
    verdicts = [outcome.verdict for outcome in outcomes if outcome.verdict is not None]
    unsettled = len(outcomes) - len(verdicts)
    counts = Counter(outcome.status.split(":")[0] for outcome in outcomes if outcome.verdict is None)
    models = sorted(
        {model_key((o.receipt or {}).get("provider"), (o.receipt or {}).get("model")) for o in outcomes if o.receipt}
    )

    charge_summary: dict[str, Any] | None = None
    if charge:
        try:
            charge_summary = charge_pending_receipts(ledger, root=root, supervisor_factory=supervisor_factory)
        except Exception as exc:  # noqa: BLE001 - 记账失败必须让调用方看见，流水保持未入账
            charge_summary = {"error": str(exc)}
            print(f"[judge-relay] ✗ 回执未能计入预算（下次中继补记）：{exc}")

    if verdicts:
        verdicts_path = directory / f"relay-verdicts-{int(now())}.json"
        verdicts_path.write_text(json.dumps(verdicts, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[judge-relay] 裁决文件 → {verdicts_path}")
        print(f"[judge-relay] 结算执行：bugx engine judge --settle {verdicts_path}")

    detail = "，".join(f"{name} {count}" for name, count in sorted(counts.items()))
    print(
        f"[judge-relay] 云端判读 {len(verdicts)}/{len(packages)}：模型 {', '.join(models) or '无'}；"
        + (f"未裁决 {unsettled}（{detail}）" if unsettled else "全部有裁决")
    )
    if charge_summary and "error" not in charge_summary:
        totals = ledger.totals()
        print(
            f"[judge-relay] 用量记账：本次 {charge_summary['receipts']} 份回执，"
            f"{charge_summary['cost_units']:g} cost units 已计入预算"
            + (f"；{totals['missing_usage']} 份回执未带用量" if totals["missing_usage"] else "")
        )
    return RC_OK if unsettled == 0 and not (charge_summary and "error" in charge_summary) else RC_UNSETTLED


# --- 模型校准 -----------------------------------------------------------------


def load_calibration_corpus(directory: Path) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """历史判读包与宿主原生裁决按 unit_id 配对，同一单元取最新一份。

    基线只认 ``settle_dir`` 合并出的 ``verdicts-*.json``（宿主原生裁决）；
    ``relay-verdicts-*`` 是云端裁决，不能当自己的基线。
    """
    def by_mtime(pattern: str) -> list[Path]:
        return sorted(directory.glob(pattern), key=lambda item: item.stat().st_mtime) if directory.is_dir() else []

    packages: dict[str, dict[str, Any]] = {}
    for path in by_mtime("packages-*.json"):
        for item in _load_json_list(path):
            if item.get("unit_id"):
                packages[str(item["unit_id"])] = item
    baseline: dict[str, dict[str, Any]] = {}
    for path in by_mtime("verdicts-*.json"):
        for item in _load_json_list(path):
            if item.get("unit_id") and item.get("verdict"):
                baseline[str(item["unit_id"])] = item
    return [(packages[unit_id], baseline[unit_id]) for unit_id in packages if unit_id in baseline]


def evaluate_calibration(
    comparisons: list[dict[str, Any]],
    *,
    min_agreement: float,
    max_miss_rate: float,
    min_samples: int,
    min_bug_samples: int,
) -> dict[str, Any]:
    """由逐份比对结果产出一致率、漏报率与门禁结论（fail-closed）。"""
    compared = len(comparisons)
    baseline_bugs = [item for item in comparisons if item["baseline_verdict"] == "bug"]
    missed = [item for item in baseline_bugs if item["candidate_verdict"] == "clean"]
    agreed = [item for item in comparisons if item["baseline_verdict"] == item["candidate_verdict"]]
    agreement_rate = len(agreed) / compared if compared else 0.0
    miss_rate = len(missed) / len(baseline_bugs) if baseline_bugs else 1.0
    if compared < min_samples or len(baseline_bugs) < min_bug_samples:
        status = "unverified"
        reason = (
            f"语料不足：可比对 {compared} 份（需 {min_samples}），"
            f"其中历史 bug 裁决 {len(baseline_bugs)} 份（需 {min_bug_samples}）"
        )
    elif agreement_rate >= min_agreement and miss_rate <= max_miss_rate:
        status, reason = "calibrated", "达到阈值"
    else:
        status = "rejected"
        reason = (
            f"一致率 {agreement_rate:.1%}（需 ≥ {min_agreement:.0%}）、"
            f"漏报率 {miss_rate:.1%}（需 ≤ {max_miss_rate:.0%}）"
        )
    return {
        "compared": compared,
        "agreed": len(agreed),
        "baseline_bugs": len(baseline_bugs),
        "missed": len(missed),
        "agreement_rate": round(agreement_rate, 4),
        "miss_rate": round(miss_rate, 4),
        "status": status,
        "reason": reason,
    }


def calibrate(
    *,
    model: str,
    packages_file: Path | None = None,
    work_dir: Path | None = None,
    client: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    heartbeat: Callable[[], None] | None = None,
    min_agreement: float = DEFAULT_MIN_AGREEMENT,
    max_miss_rate: float = DEFAULT_MAX_MISS_RATE,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_bug_samples: int = DEFAULT_MIN_BUG_SAMPLES,
) -> int:
    """模型上线校准：用历史判读包重放候选模型，与宿主原生裁决比对。"""
    if "/" not in model:
        print("[calibrate] --model 必须写成 provider/model（与中继回执里的 provider、model 一致）")
        return RC_UNSETTLED
    expected = model_key(*model.split("/", 1))
    denied = _consent_denied()
    if denied:
        return denied
    root = resolve_project_root()
    (heartbeat or _default_heartbeat())()
    from core.launch_phases import judge_phase

    directory = work_dir or judge_phase._judge_dir()
    pairs = load_calibration_corpus(directory)
    if packages_file:
        wanted = {str(item.get("unit_id")) for item in _load_json_list(Path(packages_file))}
        pairs = [pair for pair in pairs if str(pair[0].get("unit_id")) in wanted]
    if not pairs:
        print("[calibrate] ✗ 没有可比对的历史语料（判读包与宿主原生裁决需同时存在）")
        return RC_UNSETTLED

    ledger = ReceiptLedger(directory / "relay-receipts.jsonl")
    session = RelaySession(
        client=client or CloudClient(timeout=RELAY_TIMEOUT_SECONDS, retries=0),
        ledger=ledger,
        sleep=sleep,
        now=now,
    )
    comparisons: list[dict[str, Any]] = []
    skipped = 0
    drift = ""
    for index, (package, baseline) in enumerate(pairs, 1):
        outcome = session.judge(package, project_root=root, require_calibrated=False)
        if outcome.abort:
            drift = outcome.status
            break
        observed = model_key((outcome.receipt or {}).get("provider"), (outcome.receipt or {}).get("model"))
        if outcome.receipt and observed != expected:
            drift = f"服务端当前回执模型是 {observed}，不是 --model {expected}"
            break
        if outcome.verdict is None:
            skipped += 1
            print(f"[calibrate] [{index}/{len(pairs)}] {outcome.unit_id} 跳过（{outcome.status}）")
            continue
        comparisons.append(
            {
                "unit_id": outcome.unit_id,
                "file": str(package.get("file") or ""),
                "symbol": str(package.get("symbol") or ""),
                "baseline_verdict": str(baseline.get("verdict") or ""),
                "candidate_verdict": str(outcome.verdict.get("verdict") or ""),
                "baseline_findings": [
                    str(finding.get("title") or "")
                    for finding in (baseline.get("findings") or [])
                    if isinstance(finding, Mapping)
                ],
            }
        )
        print(f"[calibrate] [{index}/{len(pairs)}] {outcome.unit_id} 基线 {baseline.get('verdict')} / 候选 {outcome.verdict.get('verdict')}")

    if drift:
        print(f"[calibrate] ✗ 中止：{drift}；未写入已校准集合")
        return RC_UNSETTLED

    result = evaluate_calibration(
        comparisons,
        min_agreement=min_agreement,
        max_miss_rate=max_miss_rate,
        min_samples=min_samples,
        min_bug_samples=min_bug_samples,
    )
    result["model"] = expected
    result["skipped"] = skipped
    result["corpus"] = len(pairs)
    result["comparisons"] = comparisons
    report_path = directory / f"calibration-{int(now())}.json"
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    if result["status"] == "calibrated":
        models = load_calibration()
        models[expected] = {
            key: result[key]
            for key in ("compared", "agreed", "baseline_bugs", "missed", "agreement_rate", "miss_rate")
        }
        models[expected].update(
            {
                "calibrated_at": int(now()),
                "thresholds": {"min_agreement": min_agreement, "max_miss_rate": max_miss_rate},
                "report": str(report_path),
            }
        )
        save_calibration(models)
    try:
        charge_pending_receipts(ledger, root=root)
    except Exception as exc:  # noqa: BLE001 - 校准本身的支出同样不能静默丢弃
        print(f"[calibrate] ✗ 回执未能计入预算（下次中继补记）：{exc}")

    disagreements = [item for item in comparisons if item["baseline_verdict"] != item["candidate_verdict"]]
    print(
        f"[calibrate] {expected}：{result['status']}——{result['reason']}；"
        f"一致 {result['agreed']}/{result['compared']}，漏报 {result['missed']}/{result['baseline_bugs']}"
    )
    print(f"[calibrate] 报告 → {report_path}（分歧样本 {len(disagreements)} 份，并列展示供复核）")
    return RC_OK if result["status"] == "calibrated" else RC_UNSETTLED


def list_calibration() -> int:
    models = load_calibration()
    if not models:
        print("[calibrate] 已校准模型集合为空：relay 会拒绝结算任何云端裁决")
        return 1
    for key in sorted(models):
        item = models[key]
        print(
            f"[calibrate] {key}：一致率 {float(item.get('agreement_rate') or 0):.1%}、"
            f"漏报率 {float(item.get('miss_rate') or 0):.1%}（{int(item.get('compared') or 0)} 份，"
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(int(item.get('calibrated_at') or 0)))}）"
        )
    return RC_OK


def revoke_calibration(target: str) -> int:
    if "/" not in target:
        print("[revoke-calibration] 必须写成 provider/model")
        return RC_UNSETTLED
    key = model_key(*target.split("/", 1))
    models = load_calibration()
    if key not in models:
        print(f"[revoke-calibration] {key} 不在已校准集合中")
        return 1
    del models[key]
    save_calibration(models)
    print(f"[revoke-calibration] 已把 {key} 移出已校准集合")
    return RC_OK


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="bugx engine judge", description="云端判读中继与模型上线校准（DOC-021）"
    )
    parser.add_argument("--relay", action="store_true", help="把 collect 产出的判读包经服务端交给第三方模型")
    parser.add_argument("--packages", type=Path, default=None, help="判读包文件；缺省取 state/judge 下最新一份")
    parser.add_argument("--calibrate", action="store_true", help="用历史判读包校准候选模型")
    parser.add_argument("--model", default="", help="校准目标，写成 provider/model")
    parser.add_argument("--min-agreement", type=float, default=DEFAULT_MIN_AGREEMENT, help="一致率下限（默认 0.90）")
    parser.add_argument("--max-miss-rate", type=float, default=DEFAULT_MAX_MISS_RATE, help="漏报率上限（默认 0.05）")
    parser.add_argument("--min-samples", type=int, default=DEFAULT_MIN_SAMPLES, help="最少可比对样本（默认 20）")
    parser.add_argument("--min-bug-samples", type=int, default=DEFAULT_MIN_BUG_SAMPLES, help="最少历史 bug 样本（默认 5）")
    parser.add_argument("--list-calibration", action="store_true", help="列出已校准模型")
    parser.add_argument("--revoke-calibration", default="", metavar="PROVIDER/MODEL", help="把模型移出已校准集合")
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 2
    if args.list_calibration:
        return list_calibration()
    if args.revoke_calibration:
        return revoke_calibration(args.revoke_calibration)
    if args.calibrate:
        return calibrate(
            model=args.model,
            packages_file=args.packages,
            min_agreement=args.min_agreement,
            max_miss_rate=args.max_miss_rate,
            min_samples=args.min_samples,
            min_bug_samples=args.min_bug_samples,
        )
    if args.relay:
        return relay(packages_file=args.packages)
    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
