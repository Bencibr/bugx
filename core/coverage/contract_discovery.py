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
    PERMISSION_TIERS,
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
            "permission_tier": str(surface.get("permission_tier") or "unknown"),
            "auth_evidence": str(surface.get("auth_evidence") or ""),
            "controller_prefix": str(surface.get("controller_prefix") or ""),
        })
    return providers, skipped


def detect_permission_mismatches(
    endpoints: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Flag potential controller/prefix permission downgrades (candidates only, <=0.55)."""
    by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ep in endpoints:
        src = str(ep.get("source_file") or "")
        prefix = str(ep.get("controller_prefix") or "")
        by_group.setdefault((src, prefix), []).append(ep)

    privileged = {"admin", "authenticated", "registered"}
    public_or_missing = {"public", "unknown"}
    mismatches: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, int]] = set()

    for (src, prefix), group in sorted(by_group.items()):
        priv_tiers = [str(ep.get("permission_tier") or "unknown") for ep in group if ep.get("permission_tier") in privileged]
        if not priv_tiers:
            continue
        dominant = "admin" if "admin" in priv_tiers else "authenticated"
        for ep in group:
            tier = str(ep.get("permission_tier") or "unknown")
            path = str(ep.get("path") or "")
            if tier not in public_or_missing:
                continue
            # Explicit public routes (/health, /login, etc.) are excluded unless prefixed by /admin or /internal
            if ep.get("auth_evidence", "").startswith("route_hint:") and not any(
                seg in path.casefold() for seg in ("/admin", "/internal", "/manage")
            ):
                continue
            key = (str(ep.get("method") or "ALL"), path, int(ep.get("line") or 1))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            mismatches.append({
                "kind": "permission_mismatch_candidate",
                "confidence": 0.55,
                "method": key[0],
                "path": path,
                "permission_tier": tier,
                "expected_tier": dominant,
                "source_file": src,
                "controller_prefix": prefix,
                "line": key[2],
                "evidence": f"{src}:{key[2]} {key[0]} {path} tier={tier} sibling_dominant={dominant}",
                "note": "同控制器/文件存在更强鉴权要求但本端点呈公开或未知鉴权，属候选需 PoC/人工复核。",
            })

    # Path prefix guard: /admin or /internal route marked public/unknown anywhere
    for ep in endpoints:
        path = str(ep.get("path") or "")
        tier = str(ep.get("permission_tier") or "unknown")
        if any(seg in path.casefold() for seg in ("/admin", "/internal", "/manage")) and tier in public_or_missing:
            key = (str(ep.get("method") or "ALL"), path, int(ep.get("line") or 1))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            src = str(ep.get("source_file") or "")
            mismatches.append({
                "kind": "permission_mismatch_candidate",
                "confidence": 0.5,
                "method": key[0],
                "path": path,
                "permission_tier": tier,
                "expected_tier": "admin" if "/admin" in path.casefold() else "internal",
                "source_file": src,
                "line": key[2],
                "evidence": f"{src}:{key[2]} {key[0]} {path} sensitive_prefix_with_{tier}",
                "note": "敏感管理/内部路径未检测到对应鉴权标注，属候选需核验。",
            })
    return mismatches


def build_retest_packet_templates(
    routes: list[dict[str, Any]],
    *,
    base_url: str = "http://localhost:8080",
    max_packets: int = 50,
) -> list[dict[str, Any]]:
    """Generate sanitized non-evidence static HTTP/curl retest templates."""
    clean_base = str(base_url or "http://localhost:8080").rstrip("/")
    limit = max(1, min(int(max_packets), MAX_CANDIDATES_HARD))
    packets: list[dict[str, Any]] = []
    for ep in routes[:limit]:
        method = str(ep.get("method") or "GET").upper()
        if method == "ALL":
            method = "GET"
        path = str(ep.get("path") or "/")
        rendered_path = re.sub(r"\{[^}]+\}", "1", path).replace(":id", "1")
        if not rendered_path.startswith("/"):
            rendered_path = "/" + rendered_path
        tier = str(ep.get("permission_tier") or "unknown")
        headers = [f"Host: {urlsplit(clean_base).netloc or 'localhost:8080'}"]
        curl_headers = ""
        if tier != "public":
            headers.append("Authorization: Bearer <AUTH_TOKEN>")
            headers.append("Cookie: session=<SESSION_COOKIE>")
            curl_headers = " -H 'Authorization: Bearer <AUTH_TOKEN>' -H 'Cookie: session=<SESSION_COOKIE>'"
        body = '{"input":"<INPUT>"}' if method in {"POST", "PUT", "PATCH"} else ""
        if body:
            headers.append("Content-Type: application/json")
            headers.append(f"Content-Length: {len(body)}")
        http_raw = f"{method} {rendered_path} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n" + body
        curl_body = f" -H 'Content-Type: application/json' -d '{body}'" if body else ""
        curl_cmd = f"curl -i -X {method}{curl_headers}{curl_body} '{clean_base}{rendered_path}'"
        packets.append({
            "kind": "static_retest_template",
            "evidence_status": "static_template_non_evidence",
            "method": method,
            "path": path,
            "permission_tier": tier,
            "source_file": str(ep.get("source_file") or ""),
            "line": int(ep.get("line") or 1),
            "http_packet": http_raw,
            "curl_template": curl_cmd,
        })
    return packets


def reconcile_route_coverage(
    root: Path,
    *,
    manifest_path: Path | None = None,
    subpath: str | None = None,
) -> dict[str, Any]:
    """Deterministic code-truth route denominator reconciliation (Artex srcindex parity)."""
    root = Path(root).resolve()
    providers, skipped = _provider_records(root, subpath)
    tier_counts = {tier: 0 for tier in PERMISSION_TIERS}
    for ep in providers:
        tier = str(ep.get("permission_tier") or "unknown")
        tier_counts[tier if tier in tier_counts else "unknown"] += 1

    covered_scopes: set[str] = set()
    covered_sources: set[str] = set()
    mpath = manifest_path
    if mpath is None:
        try:
            import core.bugx_paths as bugx_paths

            mpath = bugx_paths.require(root).state_root / "module-coverage.md"
        except Exception:
            cand = root / ".bugx" / "module-coverage.md"
            mpath = cand if cand.is_file() else None
    if mpath is not None and mpath.is_file() and not mpath.is_symlink():
        try:
            from core.coverage.coverage_manifest import parse_manifest

            rows, _errs = parse_manifest(mpath)
            for row in rows:
                if getattr(row, "status", "") == "已覆盖":
                    clean_path = str(row.path or "").strip().strip("`")
                    covered_scopes.add(clean_path)
                    covered_sources.add(clean_path.split("::", 1)[0])
        except Exception:
            pass

    uncovered: list[dict[str, Any]] = []
    covered_count = 0
    for ep in providers:
        ep_sig = f"endpoint:{ep['method']}:{ep['path']}"
        if ep_sig in covered_scopes or str(ep.get("source_file") or "") in covered_sources:
            covered_count += 1
        else:
            uncovered.append(ep)

    mismatches = detect_permission_mismatches(providers)
    total = len(providers)
    return {
        "schema_version": SCHEMA_VERSION,
        "total_routes": total,
        "by_permission_tier": tier_counts,
        "covered_routes": covered_count,
        "uncovered_routes": len(uncovered),
        "coverage_ratio": round(covered_count / total, 4) if total else 1.0,
        "uncovered_route_samples": uncovered[:30],
        "permission_mismatches": mismatches[:50],
        "skipped_providers": skipped,
        "retest_packets": build_retest_packet_templates(uncovered or mismatches),
        "note": "路由分母基于代码扫描全量端点真源统计；错配条目与重测模板均为候选/非证据。",
    }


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
    tier_counts = {tier: 0 for tier in PERMISSION_TIERS}
    for ep in providers:
        tier = str(ep.get("permission_tier") or "unknown")
        tier_counts[tier if tier in tier_counts else "unknown"] += 1
    mismatches = detect_permission_mismatches(providers)
    return {
        "schema_version": SCHEMA_VERSION,
        "subpath": subpath,
        "providers": len(providers),
        "consumers": len(consumers),
        "matched": matched,
        "dangling_consumers": len(dangling),
        "orphan_providers": len(orphans),
        "by_permission_tier": tier_counts,
        "permission_mismatches": mismatches[:limit],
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
    "build_retest_packet_templates",
    "detect_permission_mismatches",
    "discover_contracts",
    "normalize_route",
    "reconcile_route_coverage",
    "route_matches",
]
