#!/usr/bin/env python3
"""core/hosts/catpaw.py - CatPawAI 宿主插件（DOC-239 架构）。

实测事实来源（CatPawAI 1.101.0 / ``/Applications/CatPawAI.app``）：

* identity   ← CLI 可执行文件为 ``catpawai``（``~/.catpawai/bin/catpawai``）；
               桌面端标记为 ``/Applications/CatPawAI.app``；
               项目级 Skill 目录为 ``.catpaw/skills/bugx/SKILL.md``。
* install    ← ``kind="skill"``，用户级只写入 ``~/.catpaw/skills/bugx/SKILL.md``
               （CatPawAI 原生扫描的用户技能目录）。**不得**写 IDE
               ``globalStorage/mt-idekit.mt-idekit-code/skills-catpaw``：该目录是
               CatPawAI 扩展自有的内置技能目录，扩展初始化与每 6 小时更新都会
               ``clearDirectory`` 整目录清空后重灌官方技能包，第三方文件无法持久。
               安装同时在 ``<CatPawAI User>/globalStorage/state.vscdb``（``mt-idekit.mt-idekit-code``
               的 ``mcopilot_agent_context_state__CATPAW_AGENT_CONFIG_*``）注入
               ``BugX`` / ``BugX Worker`` 自定义 Agent（``CUSTOM_AGENT``，需重启 CatPawAI 生效）。
* mcp_write  ← 全局用户级配置位于
               ``<CatPawAI User>/globalStorage/mt-idekit.mt-idekit-code/settings/mcopilot_mcp_settings.json``，
               容器键为 ``mcpServers``，无项目级 MCP 作用域（``project_relpath=None``）。
* engine_run ← 桌面端暂不开放标准无头命令行调用契约（``supports_headless=False``）。
"""

from __future__ import annotations

import os
from pathlib import Path
import platform

from .base import (
    AcpFacet,
    EngineRunFacet,
    HostPlugin,
    IdentityFacet,
    InstallFacet,
    McpWriteFacet,
    RunContext,
    STATUS_READY,
    WorkerRuntimeFacet,
)

__all__ = ["PLUGIN"]

_NAME = "catpaw"
_SKILL_REL = ".catpaw/skills/bugx/SKILL.md"
_GLOBAL_STORAGE_REL = Path("CatPawAI") / "User" / "globalStorage" / "mt-idekit.mt-idekit-code"

_CUSTOM_TITLE = "# BugX\n\n这是 CatPawAI 的 BugX Skill 入口。"

_CUSTOM_PREAMBLE = (
    "先读取全局引擎协议：\n"
    "通过 `bugx engine path --name bugx-runtime-contract.md` 和 `bugx engine path --name bugx-quick.md` 读取全局协议，\n"
    "并遵守其中的寿命、Supervisor、证据和报告协议。\n\n"
    "该入口只把任务交给当前 CatPawAI；BugX CLI 只安装资源，不启动 CatPawAI、不执行审计。\n"
    "公开 Agent 模板来源：`{project_source}`。\n"
)


def _catpaw_global_storage_dir() -> Path:
    """Return CatPawAI's mt-idekit globalStorage directory across OSes."""
    override = os.environ.get("CATPAW_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    system = platform.system()
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / _GLOBAL_STORAGE_REL
    if system == "Windows":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / _GLOBAL_STORAGE_REL
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg) / _GLOBAL_STORAGE_REL


def _mcp_settings_path() -> Path:
    override = os.environ.get("CATPAW_MCP_SETTINGS_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    return _catpaw_global_storage_dir() / "settings" / "mcopilot_mcp_settings.json"


def _mcp_config_paths(root: Path) -> tuple[Path, ...]:
    del root
    return (_mcp_settings_path(),)


def _headless_argv(ctx: RunContext) -> list[str]:
    del ctx
    raise NotImplementedError("CatPawAI 暂无标准无头命令行调用契约")


PLUGIN = HostPlugin(
    identity=IdentityFacet(
        name=_NAME,
        label="CatPawAI",
        order=22,
        executable="catpawai",
        markers=(_SKILL_REL,),
        aliases=("catpawai", "catpaw-ai"),
        native_question=True,
    ),
    status=STATUS_READY,
    install=InstallFacet(
        kind="skill",
        path=_SKILL_REL,
        entry_mode="user-registration",
        marker=_SKILL_REL,
        capabilities=frozenset({"user-agent-registration", "native-mcp-config"}),
        interaction={
            "tool": "AskQuestion",
            "single_select": "使用 CatPawAI 原生 AskQuestion 控件呈现单选，按选项唯一 value 与受控 action 执行",
            "failure": "停在当前 gate；由 CatPawAI 应用继续承接",
        },
        mcp_relpaths=(),
        worker_subagent=True,
        worker_entry_path="bugx-worker",
        custom_title=_CUSTOM_TITLE,
        custom_preamble=_CUSTOM_PREAMBLE,
        generated_dirs=(".catpaw",),
        sweepable=True,
    ),
    engine_run=EngineRunFacet(
        supports_headless=False,
        headless_argv=_headless_argv,
        autonomous_argv=_headless_argv,
        mcp_config_paths=_mcp_config_paths,
        host_surface="desktop",
        native_task=False,
    ),
    worker_runtime=WorkerRuntimeFacet(
        mode="serial",
        max_concurrency=1,
        requires_process_mode=False,
        runner_module="catpaw",
        provider_key=_NAME,
        pid_required=False,
        autonomous_cli=False,
    ),
    mcp_write=McpWriteFacet(
        container_key="mcpServers",
        writer_key=_NAME,
        project_relpath=None,
        global_scope="CatPawAI/User/globalStorage/mt-idekit.mt-idekit-code/settings/mcopilot_mcp_settings.json",
        requires_absolutize=True,
    ),
    acp=AcpFacet(plugin=_NAME),
)
