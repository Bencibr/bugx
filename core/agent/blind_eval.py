#!/usr/bin/env python3
"""core/agent/blind_eval.py — 防标签泄漏（Anti-Leakage）盲测打包与回填器（DOC-022）。

参考 BenchProctor（Apache-2.0）防标签泄漏思想独立实现：
1. 去语义匿名化：将待测用例重命名/重排为不透明标识（如 ``cases/case_0001.py``），
   消除路径与文件名中的漏洞类型、CWE 或 ``safe/vuln`` 提示；
2. 注释与契约头剥离：词法感知地剥除 BugX 夹具契约头与单行/块注释（保留字符串字面量与
   shebang），防止 LLM 通过注释猜答案；
3. 真值物理隔离：强制校验 ``out_key`` 绝不能落在盲测工作区 ``out_corpus`` 目录树内，
   违者立即 fail-closed 抛 ``BlindEvalError``；
4. 盲测回填：``unblind_findings`` 将匿名工作区产出的 findings 还原为真实 ``case_id``
   与原路径后再交给 ``agent_eval.score`` 计分。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Mapping

from core.agent import agent_eval

_HASH_COMMENT_EXTS = {".py", ".rb", ".sh", ".bash", ".yaml", ".yml"}
_SLASH_COMMENT_EXTS = {
    ".js", ".jsx", ".mjs", ".ts", ".tsx", ".go", ".java",
    ".kt", ".kts", ".rs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
    ".cs", ".swift", ".php", ".dart",
}
_FIXTURE_HEADER_PREFIXES = (
    "# bugx-sast-fixture:",
    "# bugx-sast-fixture-xfail:",
    "// bugx-sast-fixture:",
    "// bugx-sast-fixture-xfail:",
)


class BlindEvalError(ValueError):
    """盲测打包或回填契约错误。"""


def _source_extension(fixture_path: str) -> str:
    """将 ``foo.py.fixture`` 规范为真实语言后缀 ``.py``。"""
    name = Path(fixture_path).name
    if name.endswith(".fixture"):
        name = name[: -len(".fixture")]
    suffix = Path(name).suffix
    return suffix or ".txt"


def _strip_fixture_headers(source: str) -> str:
    lines = source.splitlines()
    idx = 0
    while idx < len(lines) and (
        not lines[idx].strip()
        or lines[idx].lstrip().startswith(_FIXTURE_HEADER_PREFIXES)
    ):
        idx += 1
    return "\n".join(lines[idx:]) + ("\n" if lines[idx:] else "")


def strip_comments_preserving_strings(source: str, ext: str) -> str:
    """词法感知剥离单行与块注释，严格保留字符串字面量（含 URL `http://`）与 shebang。"""
    ext = ext.lower()
    if ext not in _HASH_COMMENT_EXTS and ext not in _SLASH_COMMENT_EXTS:
        return source

    is_hash_lang = ext in _HASH_COMMENT_EXTS
    is_python = ext == ".py"
    is_go = ext == ".go"
    is_php = ext == ".php"

    out: list[str] = []
    n = len(source)
    i = 0

    # 保留首行 shebang (#!)
    if source.startswith("#!"):
        newline_pos = source.find("\n")
        if newline_pos == -1:
            return source
        out.append(source[: newline_pos + 1])
        i = newline_pos + 1

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        # Python 三引号字符串
        if is_python and ch in ("'", '"') and source[i : i + 3] == ch * 3:
            quote3 = ch * 3
            end = i + 3
            while end < n:
                if source[end] == "\\":
                    end += 2
                    continue
                if source[end : end + 3] == quote3:
                    end += 3
                    break
                end += 1
            out.append(source[i:end])
            i = end
            continue

        # Go / JS 反引号字符串（Go 反引号无转义，JS 模板字符串支持 \`）
        if ch == "`" and (is_go or ext in _SLASH_COMMENT_EXTS):
            end = i + 1
            while end < n:
                if not is_go and source[end] == "\\":
                    end += 2
                    continue
                if source[end] == "`":
                    end += 1
                    break
                end += 1
            out.append(source[i:end])
            i = end
            continue

        # 单/双引号字符串字面量
        if ch in ("'", '"'):
            quote = ch
            end = i + 1
            while end < n:
                if source[end] == "\\":
                    end += 2
                    continue
                if source[end] == quote:
                    end += 1
                    break
                end += 1
            out.append(source[i:end])
            i = end
            continue

        # `#` 行注释（Python / Ruby / Shell / PHP）
        if ch == "#" and (is_hash_lang or is_php):
            while i < n and source[i] != "\n":
                i += 1
            continue

        # `//` 与 `/* ... */` 注释
        if not is_hash_lang and ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue

        if not is_hash_lang and ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i = min(n, i + 2)
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _ensure_separate_paths(corpus_dir: Path, key_path: Path) -> None:
    corpus_resolved = corpus_dir.resolve()
    key_resolved = key_path.resolve()
    if key_resolved == corpus_resolved:
        raise BlindEvalError("answer_key 路径不能与盲测语料目录相同")
    try:
        key_resolved.relative_to(corpus_resolved)
    except ValueError:
        return
    raise BlindEvalError(
        f"安全阻断：answer_key ({key_path}) 不得位于盲测工作区 ({corpus_dir}) 之内"
    )


def materialize_blind_corpus(
    cases_payload: Mapping[str, Any],
    root: Path,
    out_corpus_dir: Path,
    out_key_path: Path,
    *,
    strip_comments: bool = True,
    salt: str = "bugx-blind-v1",
) -> dict[str, Any]:
    """将评测集脱敏打包为防标签泄漏工作区，并外置真值密钥清单。"""
    _ensure_separate_paths(out_corpus_dir, out_key_path)
    cases = agent_eval.validate_cases(dict(cases_payload), root)

    # 确定性但无语义的伪随机排序，避免按原列表顺序推断正负例分布
    ordered = sorted(
        cases,
        key=lambda c: hashlib.sha256(f"{salt}:{c['id']}".encode("utf-8")).hexdigest(),
    )

    cases_subdir = out_corpus_dir / "cases"
    cases_subdir.mkdir(parents=True, exist_ok=True)

    public_cases: list[dict[str, Any]] = []
    truth_cases: list[dict[str, Any]] = []
    answer_mapping: dict[str, dict[str, Any]] = {}
    path_to_blind_id: dict[str, str] = {}

    for index, case in enumerate(ordered, 1):
        src_path = (root / case["fixture"]).resolve()
        raw_source = src_path.read_text(encoding="utf-8", errors="replace")
        cleaned = _strip_fixture_headers(raw_source)
        ext = _source_extension(case["fixture"])
        if strip_comments:
            cleaned = strip_comments_preserving_strings(cleaned, ext)

        blind_id = f"CASE-{index:04d}"
        blind_rel = f"cases/case_{index:04d}{ext}"
        target = out_corpus_dir / blind_rel
        target.write_text(cleaned, encoding="utf-8")

        public_cases.append({"id": blind_id, "fixture": blind_rel})
        expected_vuln = bool(case.get("expected_vulnerable", True))
        cwe_val = str(case.get("cwe") or "")
        truth_cases.append({
            "id": blind_id,
            "path": blind_rel,
            "cwe": cwe_val or "CWE-Unknown",
            "vulnerable": expected_vuln,
        })
        answer_mapping[blind_id] = {
            "original_case_id": case["id"],
            "original_fixture": case["fixture"],
            "blind_fixture": blind_rel,
            "expected_vulnerable": expected_vuln,
            "cwe": cwe_val,
            "root_cause": str(case.get("root_cause") or ""),
        }
        path_to_blind_id[blind_rel] = blind_id

    public_cases_payload = {
        "schema_version": 1,
        "blind": True,
        "cases": public_cases,
    }
    public_manifest_path = out_corpus_dir / "blind_cases.json"
    public_manifest_path.write_text(
        json.dumps(public_cases_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    key_payload = {
        "schema_version": 1,
        "cases_total": len(ordered),
        "cases": truth_cases,
        "mapping": answer_mapping,
        "path_to_blind_id": path_to_blind_id,
    }
    out_key_path.parent.mkdir(parents=True, exist_ok=True)
    out_key_path.write_text(
        json.dumps(key_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        "ok": True,
        "cases_total": len(ordered),
        "out_corpus_dir": str(out_corpus_dir),
        "public_manifest": str(public_manifest_path),
        "out_key_path": str(out_key_path),
        "strip_comments": strip_comments,
    }


def unblind_findings(
    findings_payload: Mapping[str, Any],
    answer_key: Mapping[str, Any],
) -> dict[str, Any]:
    """将盲测工作区产出的 findings 映射回原 ``case_id`` 与原证据路径，以便 ``agent_eval`` 评分。"""
    if answer_key.get("schema_version") != 1 or not isinstance(answer_key.get("mapping"), dict):
        raise BlindEvalError("answer_key 格式无效")
    mapping: dict[str, dict[str, Any]] = answer_key["mapping"]
    path_to_blind: dict[str, str] = dict(answer_key.get("path_to_blind_id") or {})

    unblinded_findings: list[dict[str, Any]] = []
    for raw_finding in findings_payload.get("findings") or []:
        if not isinstance(raw_finding, dict):
            continue
        finding = dict(raw_finding)
        blind_id = finding.get("case_id")
        if blind_id not in mapping:
            for ev in finding.get("evidence") or []:
                if isinstance(ev, dict) and isinstance(ev.get("path"), str):
                    ev_norm = ev["path"].replace("\\", "/").lstrip("./")
                    if ev_norm in path_to_blind:
                        blind_id = path_to_blind[ev_norm]
                        break
        entry = mapping.get(str(blind_id or ""))
        if entry is not None:
            finding["case_id"] = entry["original_case_id"]
            if isinstance(finding.get("evidence"), list):
                restored_ev = []
                for ev in finding["evidence"]:
                    if isinstance(ev, dict):
                        ev_copy = dict(ev)
                        ev_norm = str(ev_copy.get("path") or "").replace("\\", "/").lstrip("./")
                        if ev_norm == entry["blind_fixture"]:
                            ev_copy["path"] = entry["original_fixture"]
                        restored_ev.append(ev_copy)
                finding["evidence"] = restored_ev
        unblinded_findings.append(finding)

    restored = dict(findings_payload)
    restored["findings"] = unblinded_findings
    return restored


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    pack_p = sub.add_parser("pack", help="生成防标签泄漏盲测工作区与外置真值密钥")
    pack_p.add_argument("--cases", type=Path, required=True)
    pack_p.add_argument("--root", type=Path, default=Path.cwd())
    pack_p.add_argument("--out-corpus", type=Path, required=True)
    pack_p.add_argument("--out-key", type=Path, required=True)
    pack_p.add_argument("--keep-comments", action="store_true")
    pack_p.add_argument("--salt", default="bugx-blind-v1")

    unblind_p = sub.add_parser("unblind", help="将盲测 findings 还原为真实 case_id")
    unblind_p.add_argument("--findings", type=Path, required=True)
    unblind_p.add_argument("--key", type=Path, required=True)
    unblind_p.add_argument("--out", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "pack":
            cases_payload = agent_eval.load_json(args.cases)
            summary = materialize_blind_corpus(
                cases_payload,
                args.root.resolve(),
                args.out_corpus,
                args.out_key,
                strip_comments=not args.keep_comments,
                salt=args.salt,
            )
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        findings_payload = json.loads(args.findings.read_text(encoding="utf-8"))
        key_payload = json.loads(args.key.read_text(encoding="utf-8"))
        restored = unblind_findings(findings_payload, key_payload)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(restored, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps({"ok": True, "out": str(args.out), "findings": len(restored["findings"])}))
        return 0
    except (BlindEvalError, agent_eval.EvalError, OSError, json.JSONDecodeError) as exc:
        print(f"[blind_eval] ✗ {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
