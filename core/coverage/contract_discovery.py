#!/usr/bin/env python3
"""同仓 API 契约 provider/consumer 归一化候选扫描（DOC-011 C）。

只做静态、确定性、同仓匹配：

* provider 复用 ``coverage_discovery.extract_feature_surface`` 的 endpoint
  结果，不重复维护路由正则；
* consumer 只接受引号内的静态字面量（``fetch`` / ``axios`` / ``requests`` /
  ``http.Get`` 等），模板字符串、拼接、变量一律跳过；
* 只接受以 ``/`` 开头的同仓路径，以及 ``localhost`` / ``127.0.0.1`` 等
  本机完整 URL；外链不参与同仓契约匹配；
* 输出的是**候选**，不是 Finding；候选必须经过人工或差分验证才能确认。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from core.coverage.coverage_discovery import (
    discover_audit_unit_paths,
    extract_feature_surface,
)

SCHEMA_VERSION = 1
MAX_CANDIDATES_DEFAULT = 50
MAX_CANDIDATES_HARD = 200
MAX_FILE_BYTES = 512 * 1024
LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
STATIC_SUFFIXES = {
    ".js", ".mjs", ".cjs", ".css", ".map", ".png", ".jpg", ".jpeg", ".gif",
    ".svg", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".eot", ".mp4",
    ".webm", ".pdf", ".zip",
}
PROVIDER_SOURCE_SUFFIXES = {
    ".py", ".pyw", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
    ".java", ".kt", ".kts", ".go", ".rs", ".swift", ".c", ".h",
    ".cc", ".cpp", ".cxx", ".cs", ".rb", ".php", ".vue", ".svelte",
}
PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~:@%*{}\-<>]+$")

# Handler-style routers compare the path against literals instead of using a
# route decorator.  Treat these as ALL-method providers: the method is not
# statically visible, and over-matching only reduces candidate noise.
PROVIDER_COMPARE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"""(?:if|elif)\s+(?:p|path|route|url|endpoint|request\.path)\s*={2,3}\s*["'](/[^"']+)["']""",
            re.IGNORECASE,
        ),
        "path-compare",
    ),
    (
        re.compile(r"""case\s+["'](/[^"']+)["']\s*:"""),
        "switch-case",
    ),
]
PROVIDER_MEMBERSHIP_PATTERN = re.compile(
    r"""(?:if|elif)\s+[^\n:]{0,80}?\b(?:p|path|route|url|endpoint|request\.path)\s+in\s+[\(\[\{]([^\)\]\}]*)[\)\]\}]""",
    re.IGNORECASE,
)
PROVIDER_LITERAL_PATTERN = re.compile(r"""["'](/[^"']+)["']""")

CONSUMER_PATTERNS: list[tuple[re.Pattern[str], int | None, int, str, str]] = [
    (re.compile(r"""\bfetch\s*\(\s*["']([^"']+)["']"""), None, 1, "GET", "fetch"),
    (re.compile(
        r"""\baxios\.(get|post|put|delete|patch|head|options)\s*\(\s*["']([^"']+)["']""",
        re.IGNORECASE,
    ), 1, 2, "GET", "axios"),
    (re.compile(r"""\$\.(get|post)\s*\(\s*["']([^"']+)["']""", re.IGNORECASE),
     1, 2, "GET", "jquery"),
    (re.compile(
        r"""\brequests\.(get|post|put|delete|patch|head|options)\s*\(\s*["']([^"']+)["']""",
        re.IGNORECASE,
    ), 1, 2, "GET", "requests"),
    (re.compile(
        r"""\bhttpx\.(get|post|put|delete|patch|head|options)\s*\(\s*["']([^"']+)["']""",
        re.IGNORECASE,
    ), 1, 2, "GET", "httpx"),
    (re.compile(r"""\burlopen\s*\(\s*["']([^"']+)["']"""), None, 1, "GET", "urllib"),
    (re.compile(r"""\bhttp\.(Get|Post|Head)\s*\(\s*["']([^"']+)["']"""),
     1, 2, "GET", "go-http"),
]


def _normalize_path(raw: str) -> str | None:
    """Normalize one route path, or return ``None`` when it is not local/static."""
    value = str(raw or "").strip()
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        try:
            parsed = urlsplit(value)
        except ValueError:
            return None
        if (parsed.hostname or "").lower() not in LOCAL_HOSTS:
            return None
        value = parsed.path or "/"
    if not value.startswith("/") or value.startswith("//"):
        return None
    value = value.split("?", 1)[0].split("#", 1)[0]
    if any(marker in value for marker in ("${", "{{", "}}", "%s", "%d", "+")):
        return None
    value = re.sub(r"/{2,}", "/", value)
    if len(value) > 1:
        value = value.rstrip("/")
    if not value:
        value = "/"
    segments = [segment for segment in value.split("/") if segment]
    if any(not PATH_SEGMENT_RE.fullmatch(segment) for segment in segments):
        return None
    if segments and Path(segments[-1]).suffix.lower() in STATIC_SUFFIXES:
        return None
    normalized = [
        "{}" if (
            segment == "*"
            or segment.startswith(":")
            or (segment.startswith("{") and segment.endswith("}"))
            or (segment.startswith("<") and segment.endswith(">"))
        ) else segment
        for segment in segments
    ]
    return "/" + "/".join(normalized) if normalized else "/"


def normalize_route(method: str, path: str) -> str | None:
    """Return ``METHOD /normalized/path`` or ``None`` for non-contract paths."""
    normalized = _normalize_path(path)
    if normalized is None:
        return None
    method_name = str(method or "").strip().upper()
    if not method_name or method_name in {"ROUTE", "ALL"}:
        method_name = "ALL"
    return f"{method_name} {normalized}"


def _segments(path: str) -> list[str]:
    return [segment for segment in path.split("/") if segment]


def route_matches(provider_method: str, provider_path: str,
                  consumer_method: str, consumer_path: str) -> bool:
    """Match a provider route against a consumer call site."""
    if provider_method != "ALL" and consumer_method != "ALL":
        if provider_method != consumer_method:
            return False
    provider_segments = _segments(provider_path)
    consumer_segments = _segments(consumer_path)
    if len(provider_segments) != len(consumer_segments):
        return False
    for provider_segment, consumer_segment in zip(provider_segments, consumer_segments):
        if provider_segment == "{}":
            if not consumer_segment:
                return False
            continue
        if provider_segment != consumer_segment:
            return False
    return True


def _scan_consumers(root: Path, subpath: str | None) -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], int, int
]:
    try:
        source_paths = sorted(discover_audit_unit_paths(root, strict=False))
    except Exception:
        return [], [], 0, 0
    consumers: list[dict[str, Any]] = []
    compare_providers: list[dict[str, Any]] = []
    scanned = 0
    skipped = 0
    seen: set[tuple[str, str, str, int]] = set()
    seen_providers: set[tuple[str, str]] = set()
    for rel_path in source_paths:
        if subpath and not (rel_path == subpath or rel_path.startswith(subpath.rstrip("/") + "/")):
            continue
        file_path = root / rel_path
        try:
            if not file_path.is_file() or file_path.stat().st_size > MAX_FILE_BYTES:
                skipped += 1
                continue
            content = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            skipped += 1
            continue
        scanned += 1
        for line_no, line in enumerate(content.splitlines(), 1):
            line_str = line.strip()
            if not line_str or line_str.startswith(("#", "//", "/*", "*")):
                continue
            if Path(rel_path).suffix.lower() in PROVIDER_SOURCE_SUFFIXES:
                for pattern, framework in PROVIDER_COMPARE_PATTERNS:
                    match = pattern.search(line_str)
                    if not match:
                        continue
                    route = normalize_route("ALL", match.group(1))
                    if route is None:
                        continue
                    method, path = route.split(" ", 1)
                    provider_key = (method, path)
                    if provider_key in seen_providers:
                        continue
                    seen_providers.add(provider_key)
                    compare_providers.append({
                        "method": method,
                        "path": path,
                        "source_file": rel_path,
                        "line": line_no,
                        "framework": framework,
                    })
                    break
                membership = PROVIDER_MEMBERSHIP_PATTERN.search(line_str)
                if membership:
                    for raw_path in PROVIDER_LITERAL_PATTERN.findall(
                        membership.group(1),
                    ):
                        route = normalize_route("ALL", raw_path)
                        if route is None:
                            continue
                        method, path = route.split(" ", 1)
                        provider_key = (method, path)
                        if provider_key in seen_providers:
                            continue
                        seen_providers.add(provider_key)
                        compare_providers.append({
                            "method": method,
                            "path": path,
                            "source_file": rel_path,
                            "line": line_no,
                            "framework": "path-membership",
                        })
            for pattern, method_group, path_group, default_method, framework in CONSUMER_PATTERNS:
                for match in pattern.finditer(line_str):
                    method = (
                        str(match.group(method_group)).upper()
                        if method_group is not None else default_method
                    )
                    route = normalize_route(method, match.group(path_group))
                    if route is None:
                        continue
                    normalized_method, normalized_path = route.split(" ", 1)
                    key = (normalized_method, normalized_path, rel_path, line_no)
                    if key in seen:
                        continue
                    seen.add(key)
                    consumers.append({
                        "method": normalized_method,
                        "path": normalized_path,
                        "source_file": rel_path,
                        "line": line_no,
                        "framework": framework,
                    })
    return consumers, compare_providers, scanned, skipped


def _provider_records(root: Path, subpath: str | None) -> tuple[list[dict[str, Any]], int]:
    surfaces = extract_feature_surface(root, announce=False)
    providers: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    skipped = 0
    for surface in surfaces:
        if surface.get("type") != "endpoint":
            continue
        source_file = str(surface.get("source_file") or "")
        if subpath and not (
            source_file == subpath
            or source_file.startswith(subpath.rstrip("/") + "/")
        ):
            continue
        if Path(source_file).suffix.lower() not in PROVIDER_SOURCE_SUFFIXES:
            skipped += 1
            continue
        route = normalize_route(
            str(surface.get("method") or "ALL"),
            str(surface.get("path") or ""),
        )
        if route is None:
            skipped += 1
            continue
        method, path = route.split(" ", 1)
        key = (method, path)
        if key in seen:
            continue
        seen.add(key)
        providers.append({
            "method": method,
            "path": path,
            "source_file": source_file,
            "line": int(surface.get("line") or 1),
            "framework": str(surface.get("framework") or ""),
        })
    return providers, skipped


def discover_contracts(root: Path, subpath: str | None = None,
                       max_candidates: int = MAX_CANDIDATES_DEFAULT) -> dict[str, Any]:
    """Return same-repository provider/consumer contract candidates."""
    root = root.resolve()
    limit = max(1, min(int(max_candidates), MAX_CANDIDATES_HARD))
    providers, provider_skipped = _provider_records(root, subpath)
    consumers, compare_providers, scanned, consumer_skipped = _scan_consumers(
        root, subpath,
    )
    seen_providers = {(provider["method"], provider["path"]) for provider in providers}
    for provider in compare_providers:
        key = (provider["method"], provider["path"])
        if key in seen_providers:
            continue
        seen_providers.add(key)
        providers.append(provider)

    matched = 0
    provider_hits = [0] * len(providers)
    dangling: list[dict[str, Any]] = []
    for consumer in consumers:
        hit = False
        for index, provider in enumerate(providers):
            if route_matches(
                provider["method"], provider["path"],
                consumer["method"], consumer["path"],
            ):
                hit = True
                provider_hits[index] += 1
        if hit:
            matched += 1
        else:
            dangling.append(consumer)

    orphans = [
        provider for index, provider in enumerate(providers)
        if provider_hits[index] == 0
    ]
    dangling.sort(key=lambda item: (item["source_file"], item["line"], item["path"]))
    candidates = [
        {
            "kind": "api_contract_candidate",
            "confidence": 0.55,
            "method": item["method"],
            "path": item["path"],
            "source_file": item["source_file"],
            "line": item["line"],
            "framework": item["framework"],
            "evidence": f"{item['source_file']}:{item['line']} {item['method']} {item['path']}",
            "external_api_possible": True,
        }
        for item in dangling[:limit]
    ]
    skipped_files = consumer_skipped
    return {
        "schema_version": SCHEMA_VERSION,
        "subpath": subpath,
        "providers": len(providers),
        "consumers": len(consumers),
        "matched": matched,
        "dangling_consumers": len(dangling),
        "orphan_providers": len(orphans),
        "candidates": candidates,
        "orphan_provider_samples": orphans[:10],
        "truncated": len(dangling) > limit,
        "complete": skipped_files == 0,
        "scanned_files": scanned,
        "skipped_files": skipped_files,
        "skipped_providers": provider_skipped,
        "note": (
            "候选不是 Finding：悬空调用可能指向外部 API 或网关前缀，"
            "必须人工或差分验证后才能确认。"
        ),
    }


__all__ = [
    "discover_contracts",
    "normalize_route",
    "route_matches",
]
