#!/usr/bin/env python3
"""java_deps_probe.py — Java 按需 JAR 类索引与单类反编译探针（借鉴 CodeScan-Artex javadeps）。

设计边界（DOC-024 / 设计项 7）：
1. 严禁全盘遍历 ``~/.m2``：只扫描项目内 ``lib/``/``libs/``（经早剪枝 ``walk_filtered``）
   与 ``pom.xml``/``build.gradle`` 显式声明 GAV 坐标在 ``~/.m2/repository`` 的精确路径；
2. 零全量解压：读取 JAR ZIP 中央目录列出 ``.class`` 条目，过滤路径穿越与符号链接；
3. 按需单类反编译：优先使用 CFR/Vineflower JAR（``BUGX_DECOMPILER_JAR`` / ``.bugx/tools``），
   缺失时退回 JDK ``javap -c -p``，均通过 ``worker_execution.run_bounded`` 有界执行；
4. 工具缺失仅降级（``critical=False``, ``required=False``），绝不阻断启动门禁。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

for _p in Path(__file__).resolve().parents:
    if (_p / "core" / "bugx.md").is_file():
        if str(_p) not in sys.path:
            sys.path.insert(0, str(_p))
        break

from core import secure_atomic
from core.infra.fs_walk import normalize_path_key, walk_filtered
from core.probes.sca_scanner import SCAScanner
from core.supervisor.worker_execution import run_bounded

MAX_JAR_ENTRIES = 20_000
MAX_JARS_PER_INDEX = 256
MAX_DECOMPILE_BYTES = 256 * 1024
_SAFE_CLASS_RE = re.compile(r"^[A-Za-z0-9_.$]+$")


def default_m2_repository() -> Path:
    env_m2 = os.environ.get("BUGX_M2_REPOSITORY") or os.environ.get("MAVEN_REPOSITORY")
    if env_m2 and env_m2.strip():
        return Path(env_m2.strip()).expanduser()
    return Path.home() / ".m2" / "repository"


def _gav_to_m2_jar(gav: str, version: str, m2_root: Path) -> Path | None:
    if ":" not in gav or not version:
        return None
    group_id, artifact_id = gav.split(":", 1)
    group_id = group_id.strip()
    artifact_id = artifact_id.strip()
    ver = version.strip()
    if not group_id or not artifact_id or not ver:
        return None
    if any(seg in ("..", "/", "\\") for seg in (group_id, artifact_id, ver)):
        return None
    rel = Path(*group_id.split(".")) / artifact_id / ver / f"{artifact_id}-{ver}.jar"
    candidate = m2_root / rel
    try:
        resolved_root = m2_root.resolve()
        resolved_cand = candidate.resolve(strict=False)
        if not resolved_cand.is_relative_to(resolved_root):
            return None
    except OSError:
        return None
    return candidate if candidate.is_file() and not candidate.is_symlink() else None


def discover_project_jars(
    root: Path,
    *,
    m2_root: Path | None = None,
    max_jars: int = MAX_JARS_PER_INDEX,
) -> dict[str, Any]:
    """Locate project-local JARs and exact declared Maven/Gradle dependency JARs."""
    root = Path(root).resolve()
    m2_dir = m2_root if m2_root is not None else default_m2_repository()
    scanner = SCAScanner()
    deps = scanner.collect_dependencies(root)
    java_deps = [d for d in deps if str(d.get("ecosystem") or "").casefold() in {"maven", "gradle"}]

    found_jars: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    # 1. Local lib/libs/vendor-jars under project root (bounded walk_filtered, skip symlinks)
    for jar_path in walk_filtered(
        root,
        extensions=frozenset({".jar"}),
        follow_symlinks=False,
        max_files=max_jars,
        sort_entries=True,
    ):
        key = normalize_path_key(jar_path)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        try:
            rel = jar_path.relative_to(root).as_posix()
        except ValueError:
            rel = str(jar_path)
        found_jars.append({"source": "project", "label": rel, "path": str(jar_path)})

    # 2. Exact declared GAV coordinates inside local ~/.m2/repository
    missing_gav: list[str] = []
    for dep in java_deps:
        if len(found_jars) >= max_jars:
            break
        pkg = str(dep.get("package") or "")
        ver = str(dep.get("resolved_version") or dep.get("declared_version") or dep.get("version") or "")
        jar = _gav_to_m2_jar(pkg, ver, m2_dir)
        if jar is None:
            if pkg and ver:
                missing_gav.append(f"{pkg}:{ver}")
            continue
        key = normalize_path_key(jar)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        found_jars.append({"source": "m2", "label": f"{pkg}:{ver}", "path": str(jar)})

    return {
        "declared_java_deps": len(java_deps),
        "jars": found_jars,
        "missing_local_m2": sorted(set(missing_gav)),
    }


def _safe_zip_class_entries(jar_path: Path) -> list[str]:
    if jar_path.is_symlink() or not jar_path.is_file():
        return []
    classes: list[str] = []
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            for count, info in enumerate(zf.infolist()):
                if count >= MAX_JAR_ENTRIES:
                    break
                name = info.filename
                if not name.endswith(".class"):
                    continue
                if name.startswith("/") or ".." in Path(name).parts:
                    continue
                class_name = name[:-6].replace("/", ".")
                if class_name.startswith("META-INF."):
                    continue
                if _SAFE_CLASS_RE.fullmatch(class_name):
                    classes.append(class_name)
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return []
    return sorted(set(classes))


def index_jars(
    root: Path,
    *,
    m2_root: Path | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Build or refresh class index from declared Maven/Gradle JAR central directories."""
    root = Path(root).resolve()
    discovery = discover_project_jars(root, m2_root=m2_root)
    jar_entries: list[dict[str, Any]] = []
    class_to_jar: dict[str, str] = {}
    total_classes = 0

    for jar_meta in discovery["jars"]:
        jpath = Path(jar_meta["path"])
        classes = _safe_zip_class_entries(jpath)
        total_classes += len(classes)
        jar_entries.append({
            "label": jar_meta["label"],
            "source": jar_meta["source"],
            "path": jar_meta["path"],
            "class_count": len(classes),
            "classes": classes,
        })
        for cls_name in classes:
            class_to_jar.setdefault(cls_name, jar_meta["path"])

    index_payload: dict[str, Any] = {
        "schema_version": 1,
        "root": str(root),
        "declared_java_deps": discovery["declared_java_deps"],
        "jar_count": len(jar_entries),
        "class_count": total_classes,
        "missing_local_m2": discovery["missing_local_m2"],
        "jars": jar_entries,
    }
    if persist and (root / ".bugx").is_dir() and not (root / ".bugx").is_symlink():
        cache_path = root / ".bugx" / "cache" / "java-class-index.json"
        try:
            secure_atomic.atomic_write_json(cache_path, index_payload, mode=0o600, parent_mode=0o700)
        except OSError:
            pass
    return index_payload


def search_classes(
    root: Path,
    query: str,
    *,
    limit: int = 50,
    m2_root: Path | None = None,
) -> list[dict[str, str]]:
    """Search indexed JAR classes by class/package substring without full extraction."""
    needle = str(query or "").strip().casefold()
    if not needle:
        return []
    root = Path(root).resolve()
    cache_path = root / ".bugx" / "cache" / "java-class-index.json"
    index_data: dict[str, Any] | None = None
    if cache_path.is_file() and not cache_path.is_symlink():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("jars"), list):
                index_data = raw
        except (OSError, ValueError):
            index_data = None
    if index_data is None:
        index_data = index_jars(root, m2_root=m2_root, persist=False)

    matches: list[dict[str, str]] = []
    for jar in index_data.get("jars", []):
        if not isinstance(jar, dict):
            continue
        jar_path = str(jar.get("path") or "")
        label = str(jar.get("label") or "")
        for cls_name in jar.get("classes", []):
            if needle in str(cls_name).casefold():
                matches.append({"class_name": str(cls_name), "jar": label, "jar_path": jar_path})
                if len(matches) >= limit:
                    return matches
    return matches


def find_decompiler_tools() -> dict[str, str | None]:
    """Detect optional CFR/Vineflower JAR and JDK javap/java executables."""
    env_jar = os.environ.get("BUGX_DECOMPILER_JAR", "").strip()
    decompiler_jar: str | None = None
    if env_jar and Path(env_jar).is_file():
        decompiler_jar = env_jar
    else:
        tools_dir = Path.home() / ".bugx" / "tools"
        for cand in (tools_dir / "cfr.jar", tools_dir / "vineflower.jar"):
            if cand.is_file():
                decompiler_jar = str(cand)
                break
    return {
        "decompiler_jar": decompiler_jar,
        "java": shutil.which("java"),
        "javap": shutil.which("javap"),
    }


def decompile_class(
    root: Path,
    class_name: str,
    *,
    jar_path: Path | None = None,
    m2_root: Path | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """On-demand decompilation of a single Java class from an indexed JAR."""
    cls_clean = str(class_name or "").strip().replace("/", ".")
    if cls_clean.endswith(".class"):
        cls_clean = cls_clean[:-6]
    if not _SAFE_CLASS_RE.fullmatch(cls_clean):
        return {"status": "invalid_class_name", "class_name": class_name, "source": ""}

    root = Path(root).resolve()
    target_jar: Path | None = Path(jar_path).resolve() if jar_path else None
    if target_jar is None:
        hits = search_classes(root, cls_clean, limit=20, m2_root=m2_root)
        exact = next((h for h in hits if h["class_name"] == cls_clean), hits[0] if hits else None)
        if exact:
            target_jar = Path(exact["jar_path"])

    if target_jar is None or not target_jar.is_file() or target_jar.is_symlink():
        return {"status": "class_not_found", "class_name": cls_clean, "source": ""}

    entry_name = cls_clean.replace(".", "/") + ".class"
    tools = find_decompiler_tools()
    decompiler_jar = tools["decompiler_jar"]
    java_exe = tools["java"]
    javap_exe = tools["javap"]

    if decompiler_jar and java_exe:
        try:
            res = run_bounded(
                [java_exe, "-jar", decompiler_jar, str(target_jar), "--extraclasspath", str(target_jar), entry_name],
                cwd=root,
                timeout=timeout,
                max_output_bytes=MAX_DECOMPILE_BYTES,
            )
            text = (res.stdout or "").strip()
            if res.returncode == 0 and text:
                _cache_decompiled(root, cls_clean, text)
                return {
                    "status": "ok",
                    "backend": Path(decompiler_jar).name,
                    "class_name": cls_clean,
                    "jar_path": str(target_jar),
                    "source": text[:MAX_DECOMPILE_BYTES],
                }
        except Exception:
            pass

    if javap_exe:
        res = run_bounded(
            [javap_exe, "-c", "-p", "-cp", str(target_jar), cls_clean],
            cwd=root,
            timeout=timeout,
            max_output_bytes=MAX_DECOMPILE_BYTES,
        )
        text = (res.stdout or "").strip()
        if res.returncode == 0 and text:
            _cache_decompiled(root, cls_clean, text)
            return {
                "status": "ok",
                "backend": "javap",
                "class_name": cls_clean,
                "jar_path": str(target_jar),
                "source": text[:MAX_DECOMPILE_BYTES],
            }

    return {
        "status": "tool_missing",
        "class_name": cls_clean,
        "jar_path": str(target_jar),
        "detail": "未找到 CFR/Vineflower JAR 或 JDK javap；可配置 BUGX_DECOMPILER_JAR 或安装 JDK。",
        "source": "",
    }


def _cache_decompiled(root: Path, class_name: str, text: str) -> None:
    if not (root / ".bugx").is_dir() or (root / ".bugx").is_symlink():
        return
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", class_name)[:80]
    digest = hashlib.sha256(class_name.encode("utf-8")).hexdigest()[:8]
    out_path = root / ".bugx" / "cache" / "java-decompiled" / f"{slug}_{digest}.java"
    try:
        secure_atomic.atomic_write_text(out_path, text, mode=0o600, parent_mode=0o700)
    except OSError:
        pass


def inspect(root: Path) -> dict[str, Any]:
    """Readiness probe report for Java dependency indexing/decompilation."""
    root = Path(root).resolve()
    tools = find_decompiler_tools()
    discovery = discover_project_jars(root)
    has_decompiler = bool((tools["decompiler_jar"] and tools["java"]) or tools["javap"])
    has_java_context = bool(discovery["declared_java_deps"] or discovery["jars"])
    status = "READY" if (not has_java_context or has_decompiler or discovery["jars"]) else "DEGRADED"
    checks = [
        {
            "name": "java_jars",
            "ok": True,
            "detail": (
                f"declared_deps={discovery['declared_java_deps']}, "
                f"resolved_jars={len(discovery['jars'])}, "
                f"missing_m2={len(discovery['missing_local_m2'])}"
            ),
        },
        {
            "name": "decompiler_toolchain",
            "ok": has_decompiler or not has_java_context,
            "detail": (
                f"decompiler_jar={tools['decompiler_jar'] or 'none'}, javap={tools['javap'] or 'none'}"
            ),
        },
    ]
    return {
        "schema_version": 1,
        "status": status,
        "required": False,
        "critical": False,
        "root": str(root),
        "checks": checks,
        "capabilities": ["jar-central-dir-index"] + (["on-demand-decompile"] if has_decompiler else []),
        "fallbacks": {"decompile": "zipfile central directory class index"},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "index", "search", "decompile"), nargs="?", default="check")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--query", default="")
    parser.add_argument("--class-name", default="")
    parser.add_argument("--jar", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "check":
        payload = inspect(args.root)
    elif args.command == "index":
        payload = index_jars(args.root)
    elif args.command == "search":
        payload = {"status": "ok", "matches": search_classes(args.root, args.query)}
    else:
        payload = decompile_class(args.root, args.class_name or args.query, jar_path=args.jar)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False))
    return 0


__all__ = [
    "decompile_class",
    "discover_project_jars",
    "find_decompiler_tools",
    "index_jars",
    "inspect",
    "search_classes",
]


if __name__ == "__main__":
    raise SystemExit(main())
