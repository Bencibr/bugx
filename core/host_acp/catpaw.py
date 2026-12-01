#!/usr/bin/env python3
"""core/host_acp/catpaw.py - CatPawAI ACP capability declaration.

CatPawAI is a desktop IDE with Skill, Custom Agent (`state.vscdb`), and global
MCP (`mcopilot_mcp_settings.json`) integration. It does not expose a standard
headless ACP CLI contract, so this module declares `unavailable` explicitly.
"""

from __future__ import annotations

from .base import AcpPlugin

__all__ = ["CatPawAcpPlugin", "PLUGIN"]


class CatPawAcpPlugin(AcpPlugin):
    name = "catpaw"
    executable = "catpawai"
    status = "unavailable"
    reason = (
        "CatPawAI 桌面端已取证 Skill、CUSTOM_AGENT 与全局 MCP 能力，"
        "但未开放标准 ACP 无头命令行入口；ACP 探活不伪造命令行参数。"
    )
    supports_project_permissions = False


PLUGIN = CatPawAcpPlugin
