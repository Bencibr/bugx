#!/usr/bin/env python3
"""仓库级 mental model（DOC-012）。

只从**本地** lifecycle 证据做确定性聚合：incident 签名频次、类别分布、
tool_usage 命中偏好、review 覆盖比例。不读取云端通用 pattern，不输出
root_cause/reflection 等自由文本，不参与调度、覆盖或 Finding 判定。
"""

from __future__ import annotations

from typing import Any

DEFAULT_MIN_SUPPORT = 2
SIGNATURE_LIMIT = 120
CATEGORY_LIMIT = 96
TOOL_LIMIT = 96


def _text(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def build_mental_model(
    ledger_path: str,
    *,
    limit_categories: int = 5,
    limit_signatures: int = 5,
    limit_tools: int = 5,
    min_support: int = DEFAULT_MIN_SUPPORT,
) -> dict[str, Any]:
    from core.ledger import lesson_ledger as ledger

    result: dict[str, Any] = {
        "status": "insufficient_data",
        "basis": {
            "incidents": 0, "reviews": 0, "patterns": 0, "tool_records": 0,
        },
        "categories": [],
        "recurring_signatures": [],
        "tool_preferences": [],
        "truncated": False,
    }
    db = ledger.database_path(ledger_path)
    if not db.is_file() or db.is_symlink():
        result["reason"] = "ledger_missing"
        return result
    with ledger.connect_ledger(db, readonly=True) as c:
        ledger.validate_pattern(c, db)
        incident_count = int(c.execute(
            "SELECT COUNT(*) FROM incidents WHERE status='active'"
        ).fetchone()[0])
        review_count = int(c.execute("SELECT COUNT(*) FROM reviews").fetchone()[0])
        pattern_count = int(c.execute(
            "SELECT COUNT(*) FROM patterns WHERE status IN ('active','candidate')"
        ).fetchone()[0])
        tool_count = int(c.execute("SELECT COUNT(*) FROM tool_usage").fetchone()[0])
        result["basis"] = {
            "incidents": incident_count,
            "reviews": review_count,
            "patterns": pattern_count,
            "tool_records": tool_count,
        }
        if incident_count < min_support:
            result["reason"] = "insufficient_incidents"
            return result

        categories = c.execute(
            "SELECT p.category, COUNT(*) AS n, "
            "SUM(CASE WHEN i.decision='fixed' THEN 1 ELSE 0 END) AS fixed "
            "FROM incidents i JOIN patterns p ON p.pattern_id=i.pattern_id "
            "WHERE i.status='active' AND p.category IS NOT NULL AND p.category!='' "
            "GROUP BY p.category ORDER BY n DESC, p.category ASC LIMIT ?",
            (limit_categories,),
        ).fetchall()
        result["categories"] = [
            {
                "category": _text(row[0], CATEGORY_LIMIT),
                "confirmed_incidents": int(row[1]),
                "fixed_incidents": int(row[2] or 0),
            }
            for row in categories
        ]

        signatures = c.execute(
            "SELECT signature, COUNT(*) AS n, MAX(created_at) "
            "FROM incidents WHERE status='active' AND signature!='' "
            "GROUP BY signature ORDER BY n DESC, signature ASC LIMIT ?",
            (limit_signatures,),
        ).fetchall()
        result["recurring_signatures"] = [
            {
                "signature": _text(row[0], SIGNATURE_LIMIT),
                "count": int(row[1]),
                "last_seen": str(row[2] or ""),
            }
            for row in signatures
        ]

        tools = c.execute(
            "SELECT category, tool_name, COUNT(*) AS n FROM tool_usage "
            "WHERE outcome='hit' GROUP BY category, tool_name "
            "ORDER BY n DESC, category ASC, tool_name ASC LIMIT ?",
            (limit_tools,),
        ).fetchall()
        result["tool_preferences"] = [
            {
                "category": _text(row[0], CATEGORY_LIMIT),
                "tool": _text(row[1], TOOL_LIMIT),
                "hits": int(row[2]),
            }
            for row in tools
        ]
        result["status"] = "ok"
        return result
