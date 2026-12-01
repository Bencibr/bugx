"""四个启动策略（审查/轮询/修复/提交）的规范值域与输入归一。

写入侧（``bugx project settings --set-*``、WebUI、``update_project_settings``）与
读侧（``bugx engine pre``）共用本模块：凡能写入的值都必须被 pre 接受。别名只在
这里出现一次；不在别名表里的值一律拒绝，不做旧值迁移。
"""

from __future__ import annotations

POLICY_FIELDS: tuple[str, ...] = (
    "review_mode", "polling_policy", "fix_mode", "commit_policy",
)

#: 运行态合法值。``commit_policy`` 的 ``not_applicable`` 是 log-only Life 的内部派生态，
#: 不是用户可写值，因此只出现在这里而不出现在别名表。
REVIEW_MODES: frozenset[str] = frozenset({"mcp-auto", "manual"})
POLLING_POLICIES: frozenset[str] = frozenset({"auto", "manual"})
FIX_MODES: tuple[str, ...] = ("auto", "log-only")
COMMIT_POLICIES: frozenset[str] = frozenset({"life", "round", "manual", "not_applicable"})

#: 策略键 → 规范值（按展示顺序）→ 接受的输入别名（含规范值本身）。
#: ``review_mode`` 的 ``auto`` 是 ``bugx init`` 历史默认种子与文档登记的基线值，
#: 存量项目配置大量使用，因此保留为 ``mcp-auto`` 的输入别名。
_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "review_mode": {
        "mcp-auto": ("mcp-auto", "mcp", "mcp_auto", "auto", "automatic", "自动", "自动审查", "mcp自动"),
        "manual": ("manual", "man", "手动", "手动审查"),
    },
    "polling_policy": {
        "auto": ("auto", "a", "automation", "automatic"),
        "manual": ("manual", "man", "m"),
    },
    "fix_mode": {
        "auto": ("auto", "automatic", "自动", "fix"),
        "log-only": ("log-only", "logonly", "log", "仅记录", "record"),
    },
    "commit_policy": {
        "life": ("life", "每个life", "每个 life"),
        "round": ("round", "每个round", "每个 round"),
        "manual": ("manual", "手动", "none", "no-submit", "no_submit", "不提交", "不自动提交"),
    },
}
_LOOKUP: dict[str, dict[str, str]] = {
    field: {alias: canonical for canonical, aliases in groups.items() for alias in aliases}
    for field, groups in _ALIASES.items()
}
_SETTINGS_FLAG: dict[str, str] = {
    "review_mode": "--set-review",
    "polling_policy": "--set-polling",
    "fix_mode": "--set-auto-fix",
    "commit_policy": "--set-commit",
}


def normalize_policy(field: str, value: object) -> str | None:
    """把任意输入归一为 ``field`` 的规范值；非法输入返回 ``None``。"""
    groups = _LOOKUP.get(field)
    if groups is None or not isinstance(value, str):
        return None
    return groups.get(value.strip().lower())


def policy_choices(field: str) -> tuple[str, ...]:
    """``field`` 的用户可写规范值，按展示顺序。"""
    return tuple(_ALIASES[field])


def policy_reset_hint(field: str) -> str:
    """把 ``field`` 重置为合法值的可执行命令。"""
    return (
        f"bugx project settings --root <ROOT> {_SETTINGS_FLAG[field]} "
        f"<{'|'.join(policy_choices(field))}>"
    )


def policy_invalid_message(field: str, value: object) -> str:
    """非法策略值的统一拒绝文案：给出合法值与重置命令。"""
    return (
        f"{field} 收到 {value!r}，只能是 {'|'.join(policy_choices(field))}；"
        f"运行 `{policy_reset_hint(field)}` 重置"
    )
