#!/usr/bin/env python3
"""core/mcp_handlers/contract_handlers.py - 同仓 API 契约候选扫描处理器 (DOC-011 C)。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from core.coverage import contract_discovery

from .base import McpProtocolError, number_argument, optional_string


def handle_contract_scan(service: Any, arguments: Mapping[str, object]) -> dict[str, object]:
    """扫描同仓 provider/consumer，返回悬空调用候选（不是 Finding）。"""
    subpath = optional_string(arguments, "subpath")
    if subpath:
        target = (service.root / subpath).resolve()
        try:
            target.relative_to(service.root)
        except ValueError as exc:
            raise McpProtocolError("subpath 禁止跨越项目根目录", code=-32602) from exc
    max_candidates = int(number_argument(
        arguments, "max_candidates",
        default=contract_discovery.MAX_CANDIDATES_DEFAULT,
        integer=True, minimum=1,
        maximum=contract_discovery.MAX_CANDIDATES_HARD,
    ))
    include_route_reconciliation = bool(arguments.get("include_route_reconciliation", False))
    try:
        result = contract_discovery.discover_contracts(
            Path(service.root),
            subpath=subpath,
            max_candidates=max_candidates,
        )
        if include_route_reconciliation:
            result["route_reconciliation"] = contract_discovery.reconcile_route_coverage(
                Path(service.root), subpath=subpath,
            )
    except Exception as exc:  # noqa: BLE001 - 统一转成结构化 MCP 错误
        if isinstance(exc, McpProtocolError):
            raise
        raise McpProtocolError(f"契约扫描失败: {exc}", code=-32603) from exc
    return {"status": "ok", **result}


CONTRACT_HANDLERS: dict[str, Any] = {
    "bugx_contract_scan": handle_contract_scan,
}


__all__ = ["CONTRACT_HANDLERS", "handle_contract_scan"]
