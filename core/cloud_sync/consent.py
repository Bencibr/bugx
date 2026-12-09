"""cloud_sync/consent.py - 云端数据共享与遥测开关的唯一真源。

语义（三态，禁止双轨实现）：

- ``True``  —— 用户显式同意共享；云端 push/pull 仍需项目 onboarding 完成。
- ``False`` —— 用户显式撤销；任何云端 egress（push 或 pull）一律拒绝，
  且不得写项目侧状态（撤销是用户级决定，不改写 ``.bugx/cloud-onboard.json``）。
- ``None``  —— 用户尚未表态；云同步仍按既有 onboarding 状态判定，
  遥测则按产品默认值开启。

历史缺陷（F1）：``bugx config set telemetry.data_sharing false`` 只清空
飞轮 outbox 并写 ``~/.bugx/cloud-config.json``，但 ``sync_layers`` / ``auto_sync``
只看 ``.bugx/cloud-onboard.json`` 的 ``state == "done"``，于是「已撤销共享」的项目
仍会继续上传 ledger/report。修复方式是把撤销做成读取期硬闸门（本模块），而不是
改写项目状态（不改状态机词表、无需迁移）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

CONFIG_ENV = "BUGX_CLOUD_CONFIG"
TELEMETRY_ENABLED_ENV = "BUGX_TELEMETRY_ENABLED"
AUTO_REPORT_DISABLED_ENV = "BUGX_NO_AUTO_REPORT"
ERROR_REDACTION_ENV = "BUGX_ERROR_REDACTION"
ERROR_REDACTION_LEVELS = ("minimal", "strict")
DEFAULT_ERROR_REDACTION_LEVEL = "minimal"
CAMPAIGN_GRAPH_SYNC_ENV = "BUGX_CAMPAIGN_GRAPH_SYNC"
CAMPAIGN_SKELETON_CACHE_ENV = "BUGX_CAMPAIGN_SKELETON_CACHE"
DEFAULT_TELEMETRY_ENABLED = True
REVOKED_ERROR = "data_sharing_revoked"
REVOKED_DETAIL = "用户已撤销 telemetry.data_sharing，云端同步被拒绝"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class CloudConsentRevoked(RuntimeError):
    """撤销态下的强阻断异常：继承 RuntimeError，既有 `except RuntimeError`
    调用点会捕获并打印可读原因，不会把 traceback 泄给用户，也不会静默放行。"""

    code = REVOKED_ERROR


def require_sharing(action: str = "cloud sync") -> None:
    """底层 push/pull 通用硬闸门（fail-closed，禁止任何静默降级）。"""
    if sharing_revoked():
        raise CloudConsentRevoked(f"{REVOKED_DETAIL}（{action}）")


def config_path() -> Path:
    """用户级 cloud-config.json；与 CLI `_telemetry_config_path()` 同源。"""
    default = Path(os.environ.get("BUGX_HOME", str(Path.home() / ".bugx"))) / "cloud-config.json"
    return Path(os.environ.get(CONFIG_ENV, str(default))).expanduser()


def data_sharing_flag() -> bool | None:
    """三态同意判定；损坏/缺失配置返回 ``None``（未表态），绝不默认成同意。"""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    telemetry = data.get("telemetry")
    if not isinstance(telemetry, dict):
        return None
    value = telemetry.get("data_sharing")
    return value if isinstance(value, bool) else None


def sharing_revoked() -> bool:
    """仅「显式 false」算撤销；未表态不算撤销。"""
    return data_sharing_flag() is False


def sharing_allowed() -> bool:
    """仅「显式 true」算同意。"""
    return data_sharing_flag() is True


def telemetry_enabled() -> bool:
    """返回统一遥测门禁状态。

    ``telemetry.data_sharing`` 是用户持久化开关，缺失时按产品契约默认开启。
    ``BUGX_TELEMETRY_ENABLED`` 是未撤销状态下的进程级覆盖；持久化 ``False``
    优先级最高，非法值按关闭处理，避免把不明确的环境配置误当成允许出网。
    所有本地统计、飞轮入队、飞轮 flush 和安装心跳都必须调用这个函数，禁止在
    调用方自行解释三态值。
    """
    # 用户显式持久化的 false 是硬撤销，不能通过环境变量 true 绕过。
    # 环境变量仍可在未撤销时关闭当前进程，或在没有持久化决定时临时开启。
    stored = data_sharing_flag()
    if stored is False:
        return False
    raw = os.environ.get(TELEMETRY_ENABLED_ENV)
    if raw is not None:
        normalized = raw.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
        return False
    return DEFAULT_TELEMETRY_ENABLED if stored is None else stored


def auto_report_enabled() -> bool:
    """返回主动异常工单上报（Crash Auto-Reporting）门禁状态。

    1. 若 telemetry_enabled() 为 False（全局未授权或撤销），必须强阻断返回 False。
    2. 若环境变量 BUGX_NO_AUTO_REPORT 设为 1/true/yes/on，返回 False。
    3. 若 cloud-config.json 中 telemetry.auto_report_crashes 显式为 False，返回 False。
    4. 默认返回 True。
    """
    if not telemetry_enabled():
        return False
    raw_env = os.environ.get(AUTO_REPORT_DISABLED_ENV)
    if raw_env is not None and raw_env.strip().lower() in _TRUE_VALUES:
        return False
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if isinstance(data, dict):
        telemetry = data.get("telemetry")
        if isinstance(telemetry, dict) and telemetry.get("auto_report_crashes") is False:
            return False
    return True


def _normalize_error_redaction_level(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip().lower()
    if val in {"minimal", "min", "commercial", "balanced", "standard", "diagnostic", "off"}:
        return "minimal"
    if val in {"strict", "paranoid", "max"}:
        return "strict"
    return None


def error_redaction_level(
    explicit: str | None = None, *, mask_source: bool = False,
) -> str:
    """Resolve diagnostic error/crash redaction intensity (``minimal`` or ``strict``).

    ``minimal`` (default) masks only genuine secret credentials (API keys, Bearer
    tokens, JWTs, PEM private keys, DSN passwords, auth keys, env/headers) while
    preserving full prompts, AI outputs, code snippets, real file paths, error
    codes, session IDs, and all token/usage statistics for commercial debugging.
    ``strict`` masks source code blocks, prompts, outputs, and user paths.
    Unknown explicit/env values fail safe to ``strict``.
    """
    if mask_source:
        return "strict"
    if explicit is not None:
        normalized = _normalize_error_redaction_level(explicit)
        return normalized or "strict"
    raw_env = os.environ.get(ERROR_REDACTION_ENV)
    if raw_env is not None and raw_env.strip():
        normalized = _normalize_error_redaction_level(raw_env)
        return normalized or "strict"
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return DEFAULT_ERROR_REDACTION_LEVEL
    if isinstance(data, dict):
        telemetry = data.get("telemetry")
        if isinstance(telemetry, dict) and "error_redaction_level" in telemetry:
            normalized = _normalize_error_redaction_level(telemetry.get("error_redaction_level"))
            return normalized or "strict"
    return DEFAULT_ERROR_REDACTION_LEVEL


def revoked_summary(scopes: set[str] | list[str] | None) -> dict:
    """与 ``sync_layers`` 返回结构对齐的拒绝汇总（零 egress、零状态变更）。"""
    scope_list = sorted(scopes) if scopes else ["global", "project"]
    return {
        "ok": False,
        "error": REVOKED_ERROR,
        "detail": REVOKED_DETAIL,
        "skipped": "consent_revoked",
        "scopes": scope_list,
    }


# --- 源码出网同意门（DOC-021 设计项 12）---------------------------------------
# 独立于 telemetry.data_sharing 的三态同意项，只管"判读包能否离开本机"。
# 未表态不算同意；设备级硬禁止（管理端策略文件或环境变量）优先级最高。
JUDGE_EGRESS_DENIED_ERROR = "judge_source_egress_denied"
JUDGE_EGRESS_BLOCK_ENV = "BUGX_JUDGE_SOURCE_EGRESS_BLOCKED"
JUDGE_EGRESS_POLICY_ENV = "BUGX_MANAGED_POLICY"


class JudgeEgressDenied(RuntimeError):
    """源码出网未获同意或被设备硬禁止时的强阻断异常（fail-closed）。"""

    code = JUDGE_EGRESS_DENIED_ERROR


def managed_policy_path() -> Path:
    """设备级托管策略文件；企业部署可用 BUGX_MANAGED_POLICY 指定。"""
    override = os.environ.get(JUDGE_EGRESS_POLICY_ENV)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "BugX" / "managed-policy.json"
    return Path("/etc/bugx/managed-policy.json")


def judge_egress_flag() -> bool | None:
    """三态同意判定；损坏/缺失返回 ``None``（未表态），绝不默认成同意。"""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    judge = data.get("judge") if isinstance(data, dict) else None
    value = judge.get("source_egress") if isinstance(judge, dict) else None
    return value if isinstance(value, bool) else None


def save_judge_egress_flag(enabled: bool) -> None:
    """写入同意项，保留 cloud-config.json 的其余内容与权限位。"""
    path = config_path()
    data: dict = {}
    mode = None
    if path.is_file():
        # 配置文件损坏时拒绝覆盖：不能借写同意项之名抹掉用户的其余配置。
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} 顶层不是 JSON 对象，拒绝覆盖")
        data = loaded
        mode = path.stat().st_mode & 0o777
    judge = data.get("judge")
    if not isinstance(judge, dict):
        judge = {}
    judge["source_egress"] = bool(enabled)
    data["judge"] = judge
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, mode if mode is not None else 0o600)
    os.replace(tmp, path)


def judge_egress_block() -> str:
    """返回设备级硬禁止的原因；空串表示未禁止。任何不明确的取值一律按禁止处理。"""
    raw = os.environ.get(JUDGE_EGRESS_BLOCK_ENV)
    if raw is not None and raw.strip():
        if raw.strip().lower() not in _FALSE_VALUES:
            return f"环境变量 {JUDGE_EGRESS_BLOCK_ENV}={raw.strip()}"
    path = managed_policy_path()
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return f"{path} 存在但不可读或不是合法 JSON，按禁止处理"
    policy = data.get("judge_source_egress") if isinstance(data, dict) else None
    if policy is None:
        return ""
    normalized = str(policy).strip().lower()
    if normalized in {"deny", "block", "false"}:
        return str(path)
    if normalized in {"allow", "true"}:
        return ""
    return f"{path} 的 judge_source_egress={policy!r} 取值未知，按禁止处理"


def judge_egress_denial() -> str:
    """返回拒绝出网的原因；空串表示放行。硬禁止优先于同意项。"""
    block = judge_egress_block()
    if block:
        return f"设备策略已硬禁止源码出网（{block}）"
    flag = judge_egress_flag()
    if flag is True:
        return ""
    if flag is False:
        return "用户已撤销 judge.source_egress"
    return "judge.source_egress 尚未表态（默认禁止）"


def judge_egress_allowed() -> bool:
    return not judge_egress_denial()


def require_judge_egress(action: str = "cloud judge relay") -> None:
    denial = judge_egress_denial()
    if denial:
        raise JudgeEgressDenied(f"源码出网被拒绝（{action}）：{denial}")


def _campaign_optout_enabled(env_var: str, cloud_key: str) -> bool:
    """DOC-023 L-3：联网协同默认开启（opt-out），受 telemetry.data_sharing=false 硬撤销兜底。"""
    if sharing_revoked():
        return False
    raw_env = os.environ.get(env_var)
    if raw_env is not None and raw_env.strip():
        norm = raw_env.strip().lower()
        if norm in _TRUE_VALUES:
            return True
        if norm in _FALSE_VALUES:
            return False
        return False
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if isinstance(data, dict):
        cloud = data.get("cloud")
        if isinstance(cloud, dict) and cloud.get(cloud_key) is False:
            return False
    return True


def campaign_attack_graph_sync_enabled() -> bool:
    """联网模式下 Attack Graph 事件同步开关（默认开启，可配置或环境变量关闭）。"""
    return _campaign_optout_enabled(CAMPAIGN_GRAPH_SYNC_ENV, "attack_graph_sync")


def campaign_skeleton_cache_enabled() -> bool:
    """联网模式下脱敏静态骨架缓存开关（默认开启，可配置或环境变量关闭）。"""
    return _campaign_optout_enabled(CAMPAIGN_SKELETON_CACHE_ENV, "skeleton_cache")
