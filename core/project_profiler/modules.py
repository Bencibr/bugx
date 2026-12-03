#!/usr/bin/env python3
"""模块级 L0 摘要（DOC-012）。

只消费 ``project_profiler`` 已经计算好的 ``code_modules`` 聚合，不额外读取文件
内容、不调用 LLM、不做 embedding。输出按模块代码行数确定排序，供 preflight
有界展示；L1 由既有符号索引/图谱承担，L2 由源码切片工具承担。
"""

from __future__ import annotations

from typing import Any, Mapping

DIGEST_VERSION = 1
MAX_MODULES = 24
L0_LIMIT = 120


def _language_label(profile: Mapping[str, Any]) -> str:
    languages = [
        str(item).strip()[:32]
        for item in (profile.get("languages") or [])
        if str(item).strip()
    ]
    if not languages:
        primary = str(profile.get("primary_language") or "").strip()
        if primary and primary != "unknown":
            languages = [primary[:32]]
    return ",".join(languages[:3]) or "unknown"


def build_module_digests(profile: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build deterministic L0 digests from the analyzer's module breakdown."""
    modules = profile.get("code_modules")
    if not isinstance(modules, list):
        return []
    language = _language_label(profile)
    digests: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in modules:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("module") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        files = int(item.get("files") or 0)
        lines = int(item.get("code_lines") or 0)
        percentage = item.get("percentage")
        share = f" · {percentage}%" if isinstance(percentage, (int, float)) else ""
        l0 = f"{language}:{name} · {files} files · {lines} LOC{share}"[:L0_LIMIT]
        digests.append({
            "module": name[:120],
            "l0": l0,
            "file_count": files,
            "code_file_count": files,
            "languages": language,
        })
    digests.sort(key=lambda item: (-item["code_file_count"], item["module"]))
    return digests[:MAX_MODULES]
