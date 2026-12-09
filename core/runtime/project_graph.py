#!/usr/bin/env python3
"""构建源码关系图、自动发现跨模块业务链路，并生成增量审计计划。"""
from __future__ import annotations
# --- 引擎导入根（直接执行脚本时自举 core.* 命名空间）---
import sys as _sys
from pathlib import Path as _Path

for _p in _Path(__file__).resolve().parents:
    if (_p / "core" / "bugx.md").is_file():
        if str(_p) not in _sys.path:
            _sys.path.insert(0, str(_p))
        break
del _p
import sys
from pathlib import Path


import argparse
import ast
import json
import os
import re
import subprocess
from collections import defaultdict, deque
from dataclasses import asdict, dataclass

from core.retrieval import symbol_index
from core.retrieval import codebase_memory_bridge

SCHEMA_VERSION = 1
ENTRY_WORDS = {"main", "handler", "handle", "route", "endpoint", "command", "execute"}
SINK_WORDS = {
    "save", "delete", "remove", "charge", "pay", "commit", "publish", "send",
    "emit", "enqueue", "write", "update", "create",
}
# Unresolved reasons that can plausibly hide a local edge.  A callee name with
# no local candidate at all is usually an external/builtin call, not a
# resolution gap; it is counted separately so the local gap stays actionable.
LOCAL_RESOLUTION_GAP_REASONS = {"ambiguous", "missing_local_symbol", "dynamic"}
SOURCE_EXTENSIONS = (
    ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".java", ".kt", ".kts", ".go",
    ".rs", ".swift", ".c", ".h", ".cc", ".cpp", ".cxx", ".cs", ".rb",
    ".php", ".vue", ".svelte",
)


class GraphError(ValueError):
    """关系图或增量计划输入错误。"""


@dataclass(frozen=True)
class Edge:
    type: str
    source: str
    target: str
    confidence: float
    evidence: str


class GraphPassCache:
    """Per-pass cache shared by the graph, unit and inventory steps of one pass.

    ``content`` is a ``symbol_index.SourceContentCache`` so every source file is
    read once across the whole pass, and ``_graphs`` memoises graphs already
    built in this pass so asking for the same root twice does not pay the full
    index + parse cost again.

    Lifetime is one caller-owned pass, never process-global: the audited
    workspace can change between passes (edits, ``git checkout``, generated
    files), so a process-wide cache would serve stale content.  The memo hands
    back the *same* graph object, so callers must treat it as read-only.
    """

    __slots__ = ("content", "_graphs")

    def __init__(self) -> None:
        self.content = symbol_index.SourceContentCache()
        self._graphs: dict[tuple[str, str, bool], dict] = {}

    def graph(self, root: Path, knowledge_graph: str,
              compute_reach: bool = False) -> dict | None:
        return self._graphs.get((str(root), knowledge_graph, bool(compute_reach)))

    def remember(self, root: Path, knowledge_graph: str, graph: dict,
                 compute_reach: bool = False) -> None:
        self._graphs[(str(root), knowledge_graph, bool(compute_reach))] = graph


def _module_aliases(path: str) -> set[str]:
    value = Path(path).with_suffix("").as_posix().replace("/", ".")
    aliases = {value}
    if value.endswith(".__init__"):
        aliases.add(value[:-9])
    parts = value.split(".")
    for index in range(1, len(parts)):
        aliases.add(".".join(parts[index:]))
    return {item for item in aliases if item}


def _symbol_id(path: str, qualified: str) -> str:
    return f"symbol:{path}::{qualified}"


def _file_id(path: str) -> str:
    return f"file:{path}"


def _name_from_node(source: str, node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _name_from_node(source, node.value)
        return f"{base}.{node.attr}" if base else node.attr
    try:
        raw = ast.get_source_segment(source, node) or ""
        # Evidence is later embedded in a Markdown table. Complex calls such
        # as ``{...}.get(...)`` can span lines; keep the evidence one cell and
        # prevent a source pipe from changing the table schema.
        return re.sub(r"\s+", " ", raw).replace("|", "/").strip()[:240]
    except (TypeError, ValueError):
        return ""


class _PythonRelations(ast.NodeVisitor):
    def __init__(self, path: str, source: str, module_paths: dict[str, str],
                 symbols_by_file: dict[str, list[dict]], global_names: dict[str, list[str]]) -> None:
        self.path = path
        self.source = source
        self.module_paths = module_paths
        self.symbols_by_file = symbols_by_file
        self.global_names = global_names
        self.parents: list[str] = []
        self.imported_symbols: dict[str, str] = {}
        self.imported_modules: dict[str, str] = {}
        self.edges: list[Edge] = []
        # Honest call-resolution accounting (DOC-011 A).  A call site whose
        # target cannot be resolved is still evidence: it must be counted, not
        # silently dropped, or "no callers" becomes an unverifiable claim.
        self.unresolved_samples: list[dict[str, object]] = []
        self.unresolved_by_node: dict[str, int] = {}
        self.unresolved_by_reason: dict[str, int] = {}
        self.self_reference_calls = 0

    def _caller(self) -> str:
        if self.parents:
            return _symbol_id(self.path, ".".join(self.parents))
        return _file_id(self.path)

    def _target_symbol(self, path: str, name: str) -> str | None:
        candidates = [
            _symbol_id(path, item["qualified_name"])
            for item in self.symbols_by_file.get(path, [])
            if item["name"] == name
        ]
        return candidates[0] if len(candidates) == 1 else None

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            target_path = self.module_paths.get(alias.name)
            if not target_path:
                continue
            local = alias.asname or alias.name.split(".")[0]
            self.imported_modules[local] = target_path
            self.edges.append(Edge(
                "imports", _file_id(self.path), _file_id(target_path), 0.95,
                f"{self.path}:{node.lineno} import {alias.name}",
            ))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        target_path = self.module_paths.get(module)
        if target_path:
            self.edges.append(Edge(
                "imports", _file_id(self.path), _file_id(target_path), 0.95,
                f"{self.path}:{node.lineno} from {module}",
            ))
        for alias in node.names:
            local = alias.asname or alias.name
            sub_mod = f"{module}.{alias.name}" if module else alias.name
            sub_target_path = self.module_paths.get(sub_mod)
            if sub_target_path:
                self.imported_modules[local] = sub_target_path
                self.edges.append(Edge(
                    "imports", _file_id(self.path), _file_id(sub_target_path), 0.95,
                    f"{self.path}:{node.lineno} from {module} import {alias.name}",
                ))
            elif target_path:
                target = self._target_symbol(target_path, alias.name)
                if target:
                    self.imported_symbols[local] = target

    def _visit_callable(self, node: ast.AST, name: str) -> None:
        self.parents.append(name)
        self.generic_visit(node)
        self.parents.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_callable(node, node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_callable(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_callable(node, node.name)

    def _record_unresolved(self, caller: str, node: ast.Call, raw_name: str,
                           reason: str) -> None:
        self.unresolved_by_reason[reason] = self.unresolved_by_reason.get(reason, 0) + 1
        if reason in LOCAL_RESOLUTION_GAP_REASONS:
            self.unresolved_by_node[caller] = self.unresolved_by_node.get(caller, 0) + 1
        if reason in LOCAL_RESOLUTION_GAP_REASONS or len(self.unresolved_samples) < 5:
            if len(self.unresolved_samples) < 20:
                self.unresolved_samples.append({
                    "path": self.path,
                    "line": node.lineno,
                    "caller": caller,
                    "name": raw_name,
                    "reason": reason,
                })

    def visit_Call(self, node: ast.Call) -> None:
        raw_name = _name_from_node(self.source, node.func)
        caller = self._caller()
        target: str | None = None
        confidence = 0.9
        speculative = False
        reason = "dynamic"
        if isinstance(node.func, ast.Name):
            target = self.imported_symbols.get(node.func.id)
            if target is None:
                target = self._target_symbol(self.path, node.func.id)
            if target is None:
                candidates = self.global_names.get(node.func.id, [])
                if len(candidates) == 1:
                    target = candidates[0]
                else:
                    reason = "ambiguous" if len(candidates) > 1 else "external_or_unknown"
        elif isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name):
                module_path = self.imported_modules.get(node.func.value.id)
                if module_path:
                    target = self._target_symbol(module_path, node.func.attr)
                    if target is None:
                        # The local module does not define the name (possible
                        # re-export or dynamic attribute).  Keep the name-only
                        # guess for flow recall at 0.5, but account it as a
                        # local gap: the edge is not proof.
                        candidates = self.global_names.get(node.func.attr, [])
                        if len(candidates) == 1:
                            target = candidates[0]
                            confidence = 0.5
                            speculative = True
                        reason = "missing_local_symbol"
                elif target is None:
                    candidates = self.global_names.get(node.func.attr, [])
                    if len(candidates) == 1:
                        target = candidates[0]
                    else:
                        reason = (
                            "ambiguous" if len(candidates) > 1
                            else "external_or_unknown"
                        )
            # A receiver that is itself a call/subscript/closure
            # (``Path(...).resolve()``) cannot be bound by name.  Keep the
            # name-only guess for flow recall, but at 0.5 confidence and with
            # an explicit ``dynamic`` accounting entry: the edge is not proof.
            else:
                candidates = self.global_names.get(node.func.attr, [])
                if len(candidates) == 1:
                    target = candidates[0]
                    confidence = 0.5
                    speculative = True
                reason = "dynamic"
        if target and target != caller:
            self.edges.append(Edge(
                "calls", caller, target, confidence,
                f"{self.path}:{node.lineno} call {raw_name}",
            ))
            if speculative:
                # The edge is kept for flow recall, but the call site is still
                # a local resolution gap: the edge is not proof.
                self._record_unresolved(caller, node, raw_name, reason)
        elif target == caller:
            # A recursive call is resolved; it is only excluded from the edge
            # set to avoid a self-loop.  It is not a resolution gap.
            self.self_reference_calls += 1
        else:
            self._record_unresolved(caller, node, raw_name, reason)
        self.generic_visit(node)


IMPORT_PATTERNS = (
    re.compile(r"\bfrom\s+['\"]([^'\"]+)['\"]"),
    re.compile(r"\brequire\(\s*['\"]([^'\"]+)['\"]\s*\)"),
    re.compile(r"\bimport\s+['\"]([^'\"]+)['\"]"),
    re.compile(r"#include\s*[\"<]([^\">]+)[\">]"),
)

# tree-sitter 调用边：非 Python 语言的 calls 关系。置信度固定 0.5——
# 名字解析只有「本文件唯一符号 / 全局唯一符号」两档，比 Python AST 弱。
TS_CALL_CONFIDENCE = 0.5
_CALL_NODE_TYPES = {
    "call_expression", "call", "method_invocation", "method_call",
    "function_call", "call_expr",
}
_MEMBER_CALL_TYPES = {
    "member_expression", "field_access", "scoped_identifier",
    "selector_expression", "attribute",
}
_SIMPLE_NAME_TYPES = {"identifier", "field_identifier", "property_identifier", "constant"}


def _ts_call_name(function_node: object) -> str | None:
    """从调用节点的 function 字段提取被调名；支持直接名与成员访问。"""
    if function_node is None:
        return None
    node_type = function_node.type
    if node_type in _SIMPLE_NAME_TYPES:
        return function_node.text.decode("utf-8", errors="replace")
    if node_type in _MEMBER_CALL_TYPES:
        for field in ("property", "field", "attribute", "name"):
            member = function_node.child_by_field_name(field)
            if member is not None:
                return member.text.decode("utf-8", errors="replace")
    return None


def _tree_sitter_call_edges(path: str, source: str, language: str,
                            symbols_by_file: dict[str, list[dict]],
                            global_names: dict[str, list[str]]) -> dict[str, object]:
    """tree-sitter 提取非 Python 语言的 calls 边，并返回解析诚实性统计。

    未安装 tree-sitter 时不产生 parse_errors（imports 边仍由
    _generic_import_edges 提供，图保持 complete）；后端缺失由调用方通过
    ``backend`` 状态显式记录，不能把"没有调用边"当成"没有调用"。
    """
    result: dict[str, object] = {
        "edges": [],
        "backend": "missing",
        "inferred": 0,
        "unresolved": 0,
        "dynamic": 0,
        "by_node": {},
        "samples": [],
    }
    try:
        from tree_sitter_language_pack import get_parser
    except ImportError:
        return result
    result["backend"] = "available"
    try:
        tree = get_parser(language).parse(source.encode("utf-8"))
    except Exception:  # 语言包对个别语法抛出多种运行时异常
        result["backend"] = "error"
        return result
    local_symbols = symbols_by_file.get(path, [])
    edges: list[Edge] = []
    by_node: dict[str, int] = {}
    samples: list[dict[str, object]] = []
    counters = {"inferred": 0, "unresolved": 0, "dynamic": 0}

    def enclosing_id(parents: list[str]) -> str:
        return _symbol_id(path, ".".join(parents)) if parents else _file_id(path)

    def resolve(name: str) -> str | None:
        candidates = [
            _symbol_id(path, item["qualified_name"])
            for item in local_symbols if item["name"] == name
        ]
        if len(candidates) == 1:
            return candidates[0]
        globals_for_name = global_names.get(name, [])
        if len(globals_for_name) == 1:
            return globals_for_name[0]
        return None

    def walk(node: object, parents: list[str]) -> None:
        kind = symbol_index.TREE_SITTER_NODE_KINDS.get(node.type)
        child_parents = parents
        if kind:
            direct = node.child_by_field_name("name")
            if direct is not None:
                name = direct.text.decode("utf-8", errors="replace")
                child_parents = [*parents, name]
        if node.type in _CALL_NODE_TYPES:
            callee = _ts_call_name(node.child_by_field_name("function"))
            caller = enclosing_id(child_parents)
            if not callee:
                counters["dynamic"] += 1
                # A dynamic receiver can still be a local dispatch; keep it in
                # the per-node local-gap denominator.
                by_node[caller] = by_node.get(caller, 0) + 1
                if len(samples) < 10:
                    samples.append({
                        "path": path,
                        "line": node.start_point[0] + 1,
                        "caller": caller,
                        "name": "",
                        "reason": "dynamic",
                    })
            else:
                target = resolve(callee)
                if target and target != caller:
                    edges.append(Edge(
                        "calls", caller, target, TS_CALL_CONFIDENCE,
                        f"{path} call {callee}",
                    ))
                    counters["inferred"] += 1
                elif target == caller:
                    pass
                else:
                    counters["unresolved"] += 1
                    if len(samples) < 10:
                        samples.append({
                            "path": path,
                            "line": node.start_point[0] + 1,
                            "caller": caller,
                            "name": callee,
                            "reason": "external_or_unknown",
                        })
        for child in node.named_children:
            walk(child, child_parents)

    walk(tree.root_node, [])
    result.update({
        "edges": edges,
        "inferred": counters["inferred"],
        "unresolved": counters["unresolved"],
        "dynamic": counters["dynamic"],
        "by_node": by_node,
        "samples": samples,
    })
    return result


def _generic_import_edges(path: str, source: str,
                          path_lookup: dict[str, str]) -> list[Edge]:
    result: list[Edge] = []
    for line_number, line in enumerate(source.splitlines(), 1):
        for pattern in IMPORT_PATTERNS:
            for match in pattern.finditer(line):
                raw = match.group(1)
                # Relative JS/TS imports are unambiguous. For C/C++/Go and
                # similar languages also try local-looking paths; bare package
                # names remain external dependencies and are not false edges.
                if not (
                    raw.startswith(".")
                    or "/" in raw
                    or Path(raw).suffix.lower() in SOURCE_EXTENSIONS
                ):
                    continue
                candidate = (Path(path).parent / raw).as_posix()
                target = None
                for normalized in _import_path_candidates(candidate):
                    target = path_lookup.get(normalized)
                    if target:
                        break
                if target:
                    result.append(Edge(
                        "imports", _file_id(path), _file_id(target), 0.8,
                        f"{path}:{line_number} import {raw}",
                    ))
    return result


def _import_path_candidates(candidate: str) -> list[str]:
    """Resolve extensionless and explicitly extended relative imports."""
    path = Path(candidate)
    normalized = path.as_posix()
    candidates = [normalized]
    if path.suffix:
        candidates.append(path.with_suffix("").as_posix())
    else:
        candidates.extend(f"{normalized}{extension}" for extension in SOURCE_EXTENSIONS)
    candidates.extend(
        f"{normalized}/index{extension}" for extension in SOURCE_EXTENSIONS
    )
    candidates.extend(
        f"{normalized}/__init__{extension}" for extension in SOURCE_EXTENSIONS
    )
    return list(dict.fromkeys(candidates))


def _merge_unresolved(target: dict[str, int], source: dict[str, int],
                      prefix: str) -> None:
    for reason, count in source.items():
        key = f"{prefix}:{reason}"
        target[key] = target.get(key, 0) + count


def _capped_node_counts(counts: dict[str, int], limit: int = 5000) \
        -> tuple[dict[str, int], bool]:
    if len(counts) <= limit:
        return dict(sorted(counts.items())), False
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return dict(sorted(ordered)), True


def _build_resolution(
    graph: dict,
    *,
    ast_edges: int,
    tree_sitter_edges: int,
    unresolved_by_reason: dict[str, int],
    unresolved_by_node: dict[str, int],
    unresolved_samples: list[dict[str, object]],
    self_reference_calls: int,
    tree_sitter_statuses: set[str],
    python_files: int,
) -> dict:
    """Build the honest call-resolution summary for a project graph."""
    calls = [edge for edge in graph.get("edges", []) if edge.get("type") == "calls"]
    lsp_edges = sum(
        str(edge.get("evidence", "")).startswith("codebase-memory:")
        for edge in calls
    )
    by_node, by_node_truncated = _capped_node_counts(unresolved_by_node)
    unresolved_total = sum(unresolved_by_reason.values())
    unresolved_local = sum(
        count for reason, count in unresolved_by_reason.items()
        if reason.rsplit(":", 1)[-1] in LOCAL_RESOLUTION_GAP_REASONS
    )
    external_or_unknown = unresolved_total - unresolved_local
    if not tree_sitter_statuses:
        tree_sitter = "not_applicable"
    elif tree_sitter_statuses == {"available"}:
        tree_sitter = "available"
    elif "available" in tree_sitter_statuses:
        tree_sitter = "partial"
    elif "error" in tree_sitter_statuses:
        tree_sitter = "error"
    else:
        tree_sitter = "missing"
    knowledge = graph.get("knowledge_graph") or {}
    graph_complete = bool(graph.get("complete", not graph.get("parse_errors")))
    return {
        "schema_version": 1,
        "calls": {
            "total_edges": len(calls),
            "local_ast_edges": ast_edges,
            "tree_sitter_edges": tree_sitter_edges,
            "lsp_edges": lsp_edges,
            "unresolved": unresolved_total,
            "unresolved_local": unresolved_local,
            "external_or_unknown": external_or_unknown,
            "self_reference": self_reference_calls,
            "unresolved_by_reason": dict(sorted(unresolved_by_reason.items())),
            "unresolved_samples": unresolved_samples[:50],
            "unresolved_by_node": by_node,
            "by_node_truncated": by_node_truncated,
        },
        "backends": {
            "python_ast": "available" if python_files else "not_applicable",
            "tree_sitter": tree_sitter,
            "codebase_memory": str(knowledge.get("status") or "DISABLED").lower(),
        },
        "graph_complete": graph_complete,
        "call_graph_complete": (
            graph_complete and unresolved_local == 0
            and tree_sitter not in {"missing", "error"}
        ),
    }


def build_graph(root: Path, knowledge_graph: str = "auto", *,
                cache: GraphPassCache | None = None,
                compute_reach: bool = False) -> dict:
    """Build the repository relationship graph.

    ``cache`` is an optional per-pass cache.  When supplied, source files are
    read once and shared with ``symbol_index``, and a second request for the
    same root within the pass returns the graph already built instead of
    re-indexing the whole repository.  Omitting it keeps the original
    build-everything-fresh behaviour.

    ``compute_reach`` is opt-in: the reverse-reach index costs one bounded BFS
    per seed, so hot callers keep the old cost unless they ask for it.
    """
    root = root.resolve()
    if cache is None:
        cache = GraphPassCache()
    else:
        memoized = cache.graph(root, knowledge_graph, compute_reach)
        if memoized is not None:
            return memoized
    try:
        index = symbol_index.index_repository(root, strict=True, cache=cache.content)
    except symbol_index.SourceDiscoveryError as exc:
        raise GraphError(str(exc)) from exc
    symbols_by_file = {
        item["path"]: item["symbols"] for item in index["files"]
    }
    module_paths: dict[str, str] = {}
    path_lookup: dict[str, str] = {}
    global_names: dict[str, list[str]] = defaultdict(list)
    for item in index["files"]:
        path = item["path"]
        for alias in _module_aliases(path):
            module_paths.setdefault(alias, path)
        stem = str(Path(path).with_suffix(""))
        path_lookup.setdefault(path, path)
        for candidate in (stem, f"{stem}/index", f"{stem}/__init__"):
            path_lookup.setdefault(candidate, path)
        for symbol in item["symbols"]:
            global_names[symbol["name"]].append(
                _symbol_id(path, symbol["qualified_name"])
            )

    edges = [
        Edge(item["type"], item["from"], item["to"], 1.0, "symbol-index")
        for item in index["edges"]
    ]
    parse_errors: list[dict] = []
    unresolved_by_reason: dict[str, int] = {}
    unresolved_by_node: dict[str, int] = {}
    unresolved_samples: list[dict[str, object]] = []
    self_reference_calls = 0
    ast_edges = 0
    tree_sitter_edges = 0
    tree_sitter_statuses: set[str] = set()
    python_files = 0
    raw_graph_limit = os.environ.get("BUGX_GRAPH_MAX_FILES")
    max_graph_files: int | None = None
    if raw_graph_limit:
        try:
            parsed_limit = int(raw_graph_limit.strip())
            if parsed_limit >= 1:
                max_graph_files = parsed_limit
        except ValueError:
            pass
    files_to_scan = index["files"]
    graph_truncated = False
    if max_graph_files is not None and len(files_to_scan) > max_graph_files:
        graph_truncated = True
        parse_errors.append({
            "path": ".",
            "error": f"graph_file_limit_exceeded: {len(files_to_scan)} > {max_graph_files}",
        })
        files_to_scan = files_to_scan[:max_graph_files]

    for item in files_to_scan:
        path = item["path"]
        if item.get("error"):
            parse_errors.append({"path": path, "error": item["error"]})
        if item["language"] == "python":
            python_files += 1
            try:
                source = cache.content.read_text(root / path)
                tree = ast.parse(source)
            except (OSError, SyntaxError) as exc:
                if not any(error["path"] == path for error in parse_errors):
                    parse_errors.append({"path": path, "error": str(exc)})
                continue
            visitor = _PythonRelations(
                path, source, module_paths, symbols_by_file, global_names,
            )
            visitor.visit(tree)
            edges.extend(visitor.edges)
            ast_edges += sum(edge.type == "calls" for edge in visitor.edges)
            _merge_unresolved(
                unresolved_by_reason, visitor.unresolved_by_reason, "python",
            )
            for node_id, count in visitor.unresolved_by_node.items():
                unresolved_by_node[node_id] = (
                    unresolved_by_node.get(node_id, 0) + count
                )
            for sample in visitor.unresolved_samples:
                if len(unresolved_samples) < 50:
                    unresolved_samples.append(sample)
            self_reference_calls += visitor.self_reference_calls
        else:
            try:
                source = cache.content.read_text(root / path)
            except OSError as exc:
                raise GraphError(f"关系图无法读取 {path}: {exc}") from exc
            edges.extend(_generic_import_edges(path, source, path_lookup))
            language = symbol_index.TREE_SITTER_LANGUAGES.get(
                Path(path).suffix.lower(),
            )
            if language and source:
                ts_result = _tree_sitter_call_edges(
                    path, source, language, symbols_by_file, global_names,
                )
                edges.extend(ts_result["edges"])  # type: ignore[arg-type]
                tree_sitter_edges += int(ts_result["inferred"])
                tree_sitter_statuses.add(str(ts_result["backend"]))
                if int(ts_result["unresolved"]):
                    _merge_unresolved(
                        unresolved_by_reason,
                        {"external_or_unknown": int(ts_result["unresolved"])},
                        "tree_sitter",
                    )
                if int(ts_result["dynamic"]):
                    _merge_unresolved(
                        unresolved_by_reason,
                        {"dynamic": int(ts_result["dynamic"])},
                        "tree_sitter",
                    )
                for node_id, count in ts_result["by_node"].items():  # type: ignore[union-attr]
                    unresolved_by_node[node_id] = (
                        unresolved_by_node.get(node_id, 0) + int(count)
                    )
                for sample in ts_result["samples"]:  # type: ignore[union-attr]
                    if len(unresolved_samples) < 50:
                        unresolved_samples.append(sample)

    unique: dict[tuple[str, str, str], Edge] = {}
    for edge in edges:
        key = (edge.type, edge.source, edge.target)
        previous = unique.get(key)
        if previous is None or edge.confidence > previous.confidence:
            unique[key] = edge
    relationship_edges = [edge for edge in unique.values() if edge.type != "contains"]
    graph = {
        "schema_version": SCHEMA_VERSION,
        "root": ".",
        "nodes": index["nodes"],
        "edges": [asdict(edge) for edge in unique.values()],
        "parse_errors": parse_errors,
        "complete": not parse_errors,
        "graph_truncated": graph_truncated,
        "summary": {
            "files": index["summary"]["files"],
            "symbols": index["summary"]["symbols"],
            "relationships": len(relationship_edges),
            "calls": sum(edge.type == "calls" for edge in relationship_edges),
            "imports": sum(edge.type == "imports" for edge in relationship_edges),
            "parse_errors": len(parse_errors),
            "graph_truncated": graph_truncated,
        },
    }
    try:
        graph = codebase_memory_bridge.augment_graph(
            root, graph, mode=knowledge_graph,
        )
    except codebase_memory_bridge.KnowledgeGraphError as exc:
        raise GraphError(str(exc)) from exc
    relationship_edges = [
        edge for edge in graph["edges"] if edge["type"] != "contains"
    ]
    graph["summary"].update({
        "relationships": len(relationship_edges),
        "calls": sum(edge["type"] == "calls" for edge in relationship_edges),
        "imports": sum(edge["type"] == "imports" for edge in relationship_edges),
    })
    graph["resolution"] = _build_resolution(
        graph,
        ast_edges=ast_edges,
        tree_sitter_edges=tree_sitter_edges,
        unresolved_by_reason=unresolved_by_reason,
        unresolved_by_node=unresolved_by_node,
        unresolved_samples=unresolved_samples,
        self_reference_calls=self_reference_calls,
        tree_sitter_statuses=tree_sitter_statuses,
        python_files=python_files,
    )
    graph["summary"]["unresolved_calls"] = (
        graph["resolution"]["calls"]["unresolved_local"]
    )
    graph["summary"]["external_or_unknown_calls"] = (
        graph["resolution"]["calls"]["external_or_unknown"]
    )
    if compute_reach:
        graph["reach"] = _build_reach_index(graph)
        graph["summary"]["reach_nodes"] = len(graph["reach"]["nodes"])
        graph["summary"]["reach_truncated"] = graph["reach"]["truncated"]
    cache.remember(root, knowledge_graph, graph, compute_reach)
    return graph


def _node_path(node_id: str) -> str:
    value = node_id.split(":", 1)[-1]
    return value.split("::", 1)[0]


def _node_label(node_id: str) -> str:
    """Return the callable/file label, excluding its directory path."""
    value = node_id.split("::", 1)[-1]
    if "::" not in node_id:
        value = Path(value).stem
    return value.rsplit(".", 1)[-1]


def _has_keyword(node_id: str, words: set[str]) -> bool:
    """Match semantic name tokens, not arbitrary substrings in file paths."""
    tokens = set(re.findall(r"[A-Za-z0-9]+", _node_label(node_id).lower()))
    return bool(tokens & words)


# Reverse-reach index (DOC-011 B).  The index is a bounded structural lower
# bound: entry/sink seeds are heuristic, and the caps below keep one pass
# deterministic even on very large graphs.
REACH_DEPTH = 3
MAX_REACH_ENTRY_SEEDS = 64
MAX_REACH_SINK_SEEDS = 64
MAX_REACH_VISITS_PER_SEED = 3000


def _calls_adjacency(graph: dict) -> tuple[
    dict[str, list[str]], dict[str, list[str]],
    dict[str, int], dict[str, int], set[str],
]:
    forward: dict[str, list[str]] = defaultdict(list)
    reverse: dict[str, list[str]] = defaultdict(list)
    in_degree: dict[str, int] = defaultdict(int)
    out_degree: dict[str, int] = defaultdict(int)
    nodes: set[str] = set()
    for edge in graph.get("edges", []):
        if not isinstance(edge, dict) or edge.get("type") != "calls":
            continue
        source, target = edge.get("source"), edge.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            continue
        forward[source].append(target)
        reverse[target].append(source)
        in_degree[target] += 1
        out_degree[source] += 1
        nodes.update((source, target))
    return forward, reverse, in_degree, out_degree, nodes


def _reach_seeds(
    in_degree: dict[str, int], out_degree: dict[str, int], nodes: set[str],
) -> tuple[list[str], list[str], bool]:
    entry = sorted(node for node in nodes if _has_keyword(node, ENTRY_WORDS))
    entry_set = set(entry)
    structural = sorted(
        node for node in nodes
        if node not in entry_set and in_degree.get(node, 0) == 0
        and out_degree.get(node, 0) > 0
    )
    entry = [*entry, *structural]
    sink = sorted(node for node in nodes if _has_keyword(node, SINK_WORDS))
    truncated = (
        len(entry) > MAX_REACH_ENTRY_SEEDS or len(sink) > MAX_REACH_SINK_SEEDS
    )
    return (
        entry[:MAX_REACH_ENTRY_SEEDS],
        sink[:MAX_REACH_SINK_SEEDS],
        truncated,
    )


def _build_reach_index(graph: dict, max_depth: int = REACH_DEPTH) -> dict:
    """Precompute per-depth entry/sink reachability from seeds.

    Each node's value is ``[e1, e2, e3, s1, s2, s3]``: how many entry seeds
    can reach it (forward) and how many sink seeds it can reach (backward) at
    1/2/3 hops.  This is a structural lower bound, not a defect probability,
    and it never changes coverage or gating decisions.
    """
    forward, reverse, in_degree, out_degree, nodes = _calls_adjacency(graph)
    entry, sink, truncated = _reach_seeds(in_degree, out_degree, nodes)
    counts: dict[str, list[int]] = {}
    # Entry reach is downstream (who an entry can reach): follow calls forward.
    # Sink reach is upstream (who can reach a sink): follow calls backward.
    for kind, seeds, adjacency in (
        ("e", entry, forward), ("s", sink, reverse),
    ):
        for seed in seeds:
            visited: dict[str, int] = {seed: 0}
            queue: deque[tuple[str, int]] = deque([(seed, 0)])
            visits = 0
            capped = False
            while queue and not capped:
                current, depth = queue.popleft()
                if depth >= max_depth:
                    continue
                for neighbor in adjacency.get(current, ()):
                    if neighbor in visited:
                        continue
                    if visits >= MAX_REACH_VISITS_PER_SEED:
                        capped = True
                        truncated = True
                        break
                    visits += 1
                    visited[neighbor] = depth + 1
                    queue.append((neighbor, depth + 1))
            for node, depth in visited.items():
                if depth <= 0:
                    continue
                slot = counts.setdefault(node, [0, 0, 0, 0, 0, 0])
                offset = 0 if kind == "e" else 3
                slot[offset + min(depth, max_depth) - 1] += 1
    return {
        "schema_version": 1,
        "depth": max_depth,
        "seeds": {"entry": len(entry), "sink": len(sink)},
        "truncated": truncated,
        "nodes": {node: counts[node] for node in sorted(counts)},
    }


def impact_for_node(graph: dict, node_id: str,
                    max_depth: int = REACH_DEPTH) -> dict[str, object]:
    """Return one node's bounded entry/sink reachability annotation.

    ``entry`` counts entry-named callers that can reach the node (backward
    walk); ``sink`` counts sink-named callees the node can reach (forward
    walk).  This is the on-demand counterpart of :func:`_build_reach_index`;
    it never materialises the global index.
    """
    forward, reverse, _in_degree, _out_degree, nodes = _calls_adjacency(graph)
    if node_id not in nodes:
        return {
            "known": False, "depth": max_depth,
            "entry": [0] * max_depth, "sink": [0] * max_depth,
            "truncated": False,
        }

    def walk(adjacency: dict[str, list[str]], keyword_words: set[str]) \
            -> tuple[list[int], bool]:
        visited: dict[str, int] = {node_id: 0}
        queue: deque[tuple[str, int]] = deque([(node_id, 0)])
        visits = 0
        capped = False
        while queue and not capped:
            current, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for neighbor in adjacency.get(current, ()):
                if neighbor in visited:
                    continue
                if visits >= MAX_REACH_VISITS_PER_SEED:
                    capped = True
                    break
                visits += 1
                visited[neighbor] = depth + 1
                queue.append((neighbor, depth + 1))
        hits = [0] * max_depth
        for node, depth in visited.items():
            if depth <= 0:
                continue
            if _has_keyword(node, keyword_words):
                hits[depth - 1] += 1
        return hits, capped

    entry, entry_capped = walk(reverse, ENTRY_WORDS)
    sink, sink_capped = walk(forward, SINK_WORDS)
    return {
        "known": True, "depth": max_depth,
        "entry": entry, "sink": sink,
        "truncated": entry_capped or sink_capped,
    }


def _file_sequence(nodes: list[str]) -> tuple[str, ...]:
    """Collapse intra-file helper hops while preserving cross-file order."""
    sequence: list[str] = []
    for node in nodes:
        path = _node_path(node)
        if not sequence or sequence[-1] != path:
            sequence.append(path)
    return tuple(sequence)


def _strongly_connected_components(nodes: set[str], adjacency: dict[str, list[dict]]) \
        -> list[list[str]]:
    index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for edge in adjacency.get(node, []):
            target = edge["target"]
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])
        if lowlinks[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(nodes):
        if node not in indices:
            visit(node)
    return components


def _discover_business_flows_with_coverage(graph: dict, max_depth: int = 6) \
        -> tuple[list[dict], list[dict]]:
    if max_depth < 2:
        raise GraphError("flow max depth 必须至少为 2")
    # Imports describe module availability, not an executed business step.
    # Traversing them here multiplies otherwise valid call paths; imports stay
    # in the graph for dependency analysis and incremental impact planning.
    relations = [edge for edge in graph["edges"] if edge["type"] == "calls"]
    adjacency: dict[str, list[dict]] = defaultdict(list)
    indegree: dict[str, int] = defaultdict(int)
    for edge in relations:
        adjacency[edge["source"]].append(edge)
        indegree[edge["target"]] += 1
    all_nodes = set(adjacency)
    all_nodes.update(edge["target"] for edge in relations)
    components = _strongly_connected_components(all_nodes, adjacency)
    starts = [
        node for node in adjacency
        if indegree[node] == 0 or _has_keyword(node, ENTRY_WORDS)
    ]
    paths: list[tuple[list[str], list[dict]]] = []
    for start in sorted(set(starts)):
        queue: deque[tuple[list[str], list[dict]]] = deque([([start], [])])
        while queue:
            nodes, path_edges = queue.popleft()
            current = nodes[-1]
            outgoing = [edge for edge in adjacency.get(current, []) if edge["target"] not in nodes]
            is_sink = _has_keyword(current, SINK_WORDS)
            if path_edges and (is_sink or not outgoing or len(nodes) >= max_depth):
                if len({_node_path(node) for node in nodes}) >= 2:
                    paths.append((nodes, path_edges))
                continue
            for edge in outgoing:
                queue.append(([*nodes, edge["target"]], [*path_edges, edge]))

    covered_nodes = {node for nodes, _ in paths for node in nodes}
    fallback_components: set[int] = set()
    for component_index, component in enumerate(components):
        component_nodes = set(component)
        if len(component) < 2 or component_nodes.issubset(covered_nodes):
            continue
        start = sorted(component)[0]
        queue: deque[tuple[list[str], list[dict]]] = deque([([start], [])])
        while queue:
            nodes, path_edges = queue.popleft()
            current = nodes[-1]
            outgoing = [
                edge for edge in adjacency.get(current, [])
                if edge["target"] not in nodes and edge["target"] in component
            ]
            if path_edges and (not outgoing or len(nodes) >= max_depth):
                paths.append((nodes, path_edges))
                fallback_components.add(component_index)
                covered_nodes.update(component)
                break
            for edge in outgoing:
                queue.append(([*nodes, edge["target"]], [*path_edges, edge]))

    # Every path here is already a call path; import-only dependency chains
    # remain available through the graph's imports edges, not coverage tasks.
    # Business coverage is a cross-file concern.  Function-level differences
    # are already scheduled as internal units; making every call-path variant
    # a separate business task causes combinatorial growth in real projects.
    # Keep one representative for each file sequence, while the graph still
    # retains every symbol-level call edge for evidence and impact analysis.
    deduplicated: dict[tuple[str, ...], tuple[list[str], list[dict]]] = {}
    for nodes, path_edges in paths:
        file_sequence = _file_sequence(nodes)
        previous = deduplicated.get(file_sequence)
        rank = (
            sum(edge["type"] == "calls" for edge in path_edges),
            len(nodes),
            min(edge["confidence"] for edge in path_edges),
        )
        previous_rank = (-1, -1, -1.0) if previous is None else (
            sum(edge["type"] == "calls" for edge in previous[1]),
            len(previous[0]),
            min(edge["confidence"] for edge in previous[1]),
        )
        if rank > previous_rank:
            deduplicated[file_sequence] = (nodes, path_edges)
    result = []
    for index, (_, (nodes, path_edges)) in enumerate(sorted(deduplicated.items()), 1):
        result.append({
            "id": f"B{index:03d}",
            "participants": nodes,
            "files": list(_file_sequence(nodes)),
            "edge_types": [edge["type"] for edge in path_edges],
            "confidence": round(min(edge["confidence"] for edge in path_edges), 2),
            "evidence": [edge["evidence"] for edge in path_edges],
        })
    uncovered = []
    for component_index, component in enumerate(components):
        if component_index in fallback_components or set(component).issubset(covered_nodes):
            continue
        uncovered.append({
            "id": f"U{len(uncovered) + 1:03d}",
            "nodes": sorted(component),
            "files": list(dict.fromkeys(_node_path(node) for node in sorted(component))),
            "reason": "no-entry-or-flow-path",
        })
    return result, uncovered


def discover_business_flows(graph: dict, max_depth: int = 6) -> list[dict]:
    """Return business flows, preserving the historical list return type."""
    flows, _ = _discover_business_flows_with_coverage(graph, max_depth)
    return flows


def discover_business_flows_with_coverage(graph: dict, max_depth: int = 6) -> dict:
    flows, uncovered = _discover_business_flows_with_coverage(graph, max_depth)
    return {"flows": flows, "uncovered_components": uncovered}


def _git_change_details(root: Path, base: str) -> list[dict[str, str]]:
    try:
        result = subprocess.run(
            ["git", "diff", "--name-status", "-M", base, "--"], cwd=root,
            capture_output=True, text=True, timeout=30, check=False,
        )
    except OSError as exc:
        raise GraphError(f"无法运行 git: {exc}") from exc
    if result.returncode != 0:
        raise GraphError(result.stderr.strip() or f"git diff {base} 失败")
    changes: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        status = fields[0]
        if status.startswith(("R", "C")) and len(fields) >= 3:
            old_path, new_path = fields[1].strip(), fields[2].strip()
            changes[new_path] = {
                "status": "renamed" if status.startswith("R") else "copied",
                "path": new_path,
                "old_path": old_path,
            }
        else:
            path = fields[-1].strip()
            status_name = {
                "A": "added", "M": "modified", "D": "deleted",
                "T": "type_changed", "U": "unmerged",
            }.get(status[:1], status[:1].lower())
            changes[path] = {"status": status_name, "path": path}
    try:
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"], cwd=root,
            capture_output=True, text=True, timeout=30, check=False,
        )
    except OSError as exc:
        raise GraphError(f"无法运行 git: {exc}") from exc
    if untracked.returncode != 0:
        raise GraphError(untracked.stderr.strip() or "git ls-files 失败")
    for line in untracked.stdout.splitlines():
        path = line.strip()
        if path:
            changes.setdefault(path, {"status": "added", "path": path})
    return [changes[path] for path in sorted(changes)]


def changed_paths(root: Path, base: str) -> list[str]:
    """Return current and removed paths changed from ``base``."""
    details = _git_change_details(root, base)
    paths = {item["path"] for item in details}
    paths.update(item["old_path"] for item in details if item.get("old_path"))
    return sorted(paths)


def incremental_plan(root: Path, base: str, depth: int = 2) -> dict:
    root = root.resolve()
    # One pass cache for the whole plan: build_graph, audit_units and
    # inventory_snapshot all walk the same repository, so sharing the content
    # cache turns three full re-reads into a single read per file.
    cache = GraphPassCache()
    graph = build_graph(root, cache=cache, compute_reach=True)
    if not graph["complete"]:
        raise GraphError(
            "项目关系图不完整，拒绝生成增量计划: "
            + "; ".join(
                f"{item['path']}: {item['error']}" for item in graph["parse_errors"][:5]
            )
        )
    change_details = _git_change_details(root, base)
    changed = sorted({item["path"] for item in change_details} | {
        item["old_path"] for item in change_details if item.get("old_path")
    })
    changed_set = set(changed)
    relations = [edge for edge in graph["edges"] if edge["type"] in {"calls", "imports"}]
    neighbors: dict[str, set[str]] = defaultdict(set)
    for edge in relations:
        source_path = _node_path(edge["source"])
        target_path = _node_path(edge["target"])
        neighbors[source_path].add(target_path)
        neighbors[target_path].add(source_path)
    impacted = set(changed_set)
    frontier = set(changed_set)
    for _ in range(max(depth, 0)):
        frontier = {target for source in frontier for target in neighbors.get(source, set())} - impacted
        impacted.update(frontier)
    units = []
    try:
        audit_units = symbol_index.audit_units(root, strict=True, cache=cache.content)
    except symbol_index.SourceDiscoveryError as exc:
        raise GraphError(str(exc)) from exc
    for asset in symbol_index.discover_asset_paths(root, strict=True):
        relative = asset.relative_to(root).as_posix()
        audit_units.append({
            "scope": relative, "path": relative, "name": asset.name,
            "kind": "asset", "line": 1, "end_line": 1,
            "parser": "asset-inventory", "error": None,
            "content_hash": symbol_index.file_sha256(asset, cache=cache.content),
            "language": "asset",
        })
    reach_nodes = (graph.get("reach") or {}).get("nodes") or {}

    def unit_reach(unit: dict) -> list[int] | None:
        scope = str(unit.get("scope") or "")
        path = str(unit.get("path") or "")
        name = str(unit.get("name") or "")
        candidates = [f"symbol:{scope}", f"file:{path}"]
        if name:
            candidates.append(f"symbol:{path}::{name}")
        for key in candidates:
            value = reach_nodes.get(key)
            if value:
                return list(value)
        return None

    for unit in audit_units:
        path = unit["path"]
        if path not in impacted:
            continue
        score = 100 if path in changed_set else 60
        score += 10 if any(word in unit["name"].lower() for word in ENTRY_WORDS | SINK_WORDS) else 0
        reach = unit_reach(unit)
        impact_score = 0
        if reach:
            e1, e2, e3, s1, s2, s3 = reach
            impact_score = e1 * 4 + e2 * 2 + e3 + s1 * 3 + s2 + s3
            score += min(impact_score, 30)
        units.append({**unit, "priority": score, "reason": (
            "changed" if path in changed_set else "dependency-impact"
        ), "reach": reach, "impact_score": impact_score})
    units.sort(key=lambda item: (-item["priority"], item["scope"]))
    inventory = symbol_index.inventory_snapshot(root, cache=cache.content)
    resolution = graph.get("resolution") or {}
    calls_resolution = resolution.get("calls") or {}
    reach_meta = graph.get("reach") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "base": base,
        "changed_paths": changed,
        "changes": change_details,
        "impacted_paths": sorted(impacted),
        "units": units,
        "inventory_hash": inventory["inventory_hash"],
        "full_coverage_required": True,
        "note": "增量计划只改变优先顺序，不替代最终全量覆盖门禁",
        "graph_resolution": {
            "unresolved_local_calls": calls_resolution.get("unresolved_local", 0),
            "external_or_unknown_calls": calls_resolution.get("external_or_unknown", 0),
            "tree_sitter": (resolution.get("backends") or {}).get("tree_sitter"),
            "codebase_memory": (resolution.get("backends") or {}).get("codebase_memory"),
            "call_graph_complete": resolution.get("call_graph_complete", False),
        },
        "reach": {
            "depth": reach_meta.get("depth", REACH_DEPTH),
            "seeds": reach_meta.get("seeds", {"entry": 0, "sink": 0}),
            "truncated": reach_meta.get("truncated", False),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("scan", "flows", "incremental"),
                        nargs="?", default="scan")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="HEAD~1")
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--max-depth", type=int, default=6)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument(
        "--knowledge-graph", choices=("auto", "off", "on", "required"),
        default="auto",
        help="用 codebase-memory 增强调用关系；auto 仅在启动探针通过后启用",
    )
    args = parser.parse_args(argv)
    try:
        graph = build_graph(args.root, knowledge_graph=args.knowledge_graph)
        if args.command == "flows":
            payload = {"schema_version": SCHEMA_VERSION,
                       **discover_business_flows_with_coverage(graph, args.max_depth)}
        elif args.command == "incremental":
            payload = incremental_plan(args.root, args.base, args.depth)
        else:
            payload = graph
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif args.command == "scan":
            print(
                f"[project_graph] 文件 {graph['summary']['files']}，符号 "
                f"{graph['summary']['symbols']}，关系 {graph['summary']['relationships']}"
            )
        else:
            items = payload.get("flows", payload.get("units", []))
            for item in items:
                print(json.dumps(item, ensure_ascii=False))
        if graph["summary"]["parse_errors"]:
            return 1
        return 0
    except GraphError as exc:
        print(f"[project_graph] ✗ {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
