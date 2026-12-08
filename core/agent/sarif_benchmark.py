#!/usr/bin/env python3
"""core/agent/sarif_benchmark.py — 确定性 SARIF 2.1.0 基准评分器（DOC-022）。

参考 BenchProctor（Apache-2.0）评测方法论独立实现：
1. 支持机器可读真值清单（JSON 与无第三方依赖 CSV，兼容 `# test name, category, ...` 风格）；
2. 计算严格 case 级混淆矩阵（TP/FP/TN/FN）、TPR、FPR、Youden's J 与按 CWE 宏平均；
3. 支持层级化 CWE 评分（精确匹配 1.0、同族父子类 0.5、失配 0.0）与严格模式开关；
4. 支持跨文件 / 跨服务 ``codeFlows[].threadFlows[].locations[]`` 有序跳点链路独立校验，
   避免把多跳语义压扁进单文件标量。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from core.infra import sarif_common


class SarifBenchmarkError(ValueError):
    """SARIF 基准评分输入契约错误。"""


# CWE 父子族谱表：同族给予 0.5 层级分，不掩盖精确 CWE 失配。
CWE_FAMILIES: dict[str, tuple[str, ...]] = {
    "injection": (
        "CWE-74", "CWE-77", "CWE-78", "CWE-89", "CWE-90",
        "CWE-94", "CWE-95", "CWE-96", "CWE-917", "CWE-943", "CWE-1336",
    ),
    "xss": ("CWE-79", "CWE-80", "CWE-81", "CWE-83"),
    "path_file": ("CWE-22", "CWE-23", "CWE-36", "CWE-73", "CWE-98", "CWE-434"),
    "ssrf_redirect": ("CWE-918", "CWE-601"),
    "crypto_random": (
        "CWE-208", "CWE-326", "CWE-327", "CWE-328", "CWE-330", "CWE-338", "CWE-916",
    ),
    "deser_xxe": ("CWE-502", "CWE-611", "CWE-91"),
    "auth_creds": (
        "CWE-287", "CWE-306", "CWE-639", "CWE-798", "CWE-862", "CWE-863",
    ),
    "dynamic_proto": ("CWE-470", "CWE-1321"),
    "info_log": ("CWE-200", "CWE-209", "CWE-532"),
    "race_temp": ("CWE-362", "CWE-377"),
}
_CWE_TO_FAMILY: dict[str, str] = {
    cwe: family for family, members in CWE_FAMILIES.items() for cwe in members
}


@dataclass(frozen=True)
class GroundTruthCase:
    case_id: str
    path: str
    cwe: str
    vulnerable: bool
    flow_hops: tuple[str, ...] = ()


def _clean_rel_path(raw: object, *, label: str) -> str:
    text = sarif_common.normalize_uri(raw)
    if not text:
        raise SarifBenchmarkError(f"{label} 路径不能为空")
    path = Path(text)
    if path.is_absolute() or ".." in path.parts:
        raise SarifBenchmarkError(f"{label} 路径禁止绝对路径或父目录逃逸: {raw!r}")
    return text


def _parse_bool(raw: object, *, label: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and not isinstance(raw, bool) and raw in (0, 1):
        return bool(raw)
    text = str(raw or "").strip().lower()
    if text in {"true", "1", "yes", "vulnerable", "tp", "hit"}:
        return True
    if text in {"false", "0", "no", "safe", "fp", "miss", "benign"}:
        return False
    raise SarifBenchmarkError(f"{label} 布尔取值无效: {raw!r}")


def _parse_flow_hops(raw: object) -> tuple[str, ...]:
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        parts = [
            sarif_common.normalize_uri(p)
            for p in raw.replace("->", ";").split(";")
            if p.strip()
        ]
        return tuple(p for p in parts if p)
    if isinstance(raw, list):
        return tuple(
            sarif_common.normalize_uri(item)
            for item in raw
            if str(item or "").strip()
        )
    raise SarifBenchmarkError(f"flow_hops 必须是数组或分号分隔字符串: {raw!r}")


def _load_csv_truth(path: Path) -> list[GroundTruthCase]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    header_fields: list[str] | None = None
    data_lines: list[str] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            # 支持 `# test name, category, real vulnerability, cwe` 注释表头
            candidate = stripped.lstrip("#").strip()
            if "," in candidate and header_fields is None:
                parsed_cols = [c.strip().lower() for c in next(csv.reader([candidate]))]
                if any(
                    col in parsed_cols
                    for col in ("test name", "case_id", "path", "id", "real vulnerability", "vulnerable")
                ):
                    header_fields = parsed_cols
            continue
        data_lines.append(raw_line)

    if not data_lines:
        raise SarifBenchmarkError(f"CSV 真值文件为空: {path}")

    if header_fields is None:
        first_row = [c.strip().lower() for c in next(csv.reader([data_lines[0]]))]
        if any(
            col in first_row
            for col in ("test name", "case_id", "path", "id", "real vulnerability", "vulnerable")
        ):
            header_fields = first_row
            data_lines = data_lines[1:]
        else:
            header_fields = ["test name", "category", "real vulnerability", "cwe"]

    cases: list[GroundTruthCase] = []
    seen_ids: set[str] = set()
    reader = csv.DictReader(data_lines, fieldnames=header_fields)
    for row_index, row in enumerate(reader, 1):
        norm_row = {
            (k or "").strip().lower(): (v or "").strip()
            for k, v in row.items()
            if k is not None
        }
        case_id = (
            norm_row.get("case_id")
            or norm_row.get("id")
            or norm_row.get("test name")
            or f"case-{row_index}"
        )
        if case_id in seen_ids:
            raise SarifBenchmarkError(f"CSV 真值存在重复 case_id: {case_id}")
        seen_ids.add(case_id)
        rel_path = _clean_rel_path(
            norm_row.get("path") or norm_row.get("test name") or case_id,
            label=f"CSV#{row_index}({case_id})",
        )
        vuln_raw = (
            norm_row.get("vulnerable")
            if "vulnerable" in norm_row
            else norm_row.get("real vulnerability", norm_row.get("expected_vulnerable", ""))
        )
        vulnerable = _parse_bool(vuln_raw, label=f"CSV#{row_index}({case_id})")
        cwe = sarif_common.normalize_cwe(norm_row.get("cwe")) or "CWE-Unknown"
        flow_hops = _parse_flow_hops(norm_row.get("flow_hops"))
        cases.append(
            GroundTruthCase(
                case_id=case_id,
                path=rel_path,
                cwe=cwe,
                vulnerable=vulnerable,
                flow_hops=flow_hops,
            )
        )
    if not cases:
        raise SarifBenchmarkError(f"CSV 真值没有有效记录: {path}")
    return cases


def _load_json_truth(path: Path) -> list[GroundTruthCase]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SarifBenchmarkError(f"无法解析 JSON 真值 {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise SarifBenchmarkError("JSON 真值 schema_version 必须为 1")
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise SarifBenchmarkError("JSON 真值 cases 必须是非空数组")
    cases: list[GroundTruthCase] = []
    seen: set[str] = set()
    for idx, entry in enumerate(raw_cases, 1):
        if not isinstance(entry, dict):
            raise SarifBenchmarkError(f"JSON case #{idx} 必须是对象")
        case_id = str(entry.get("id") or "").strip()
        if not case_id:
            raise SarifBenchmarkError(f"JSON case #{idx} 缺 id")
        if case_id in seen:
            raise SarifBenchmarkError(f"JSON 真值存在重复 id: {case_id}")
        seen.add(case_id)
        rel_path = _clean_rel_path(
            entry.get("path") or entry.get("fixture") or case_id,
            label=case_id,
        )
        if "vulnerable" in entry:
            vuln_raw = entry["vulnerable"]
        elif "expected_vulnerable" in entry:
            vuln_raw = entry["expected_vulnerable"]
        else:
            raise SarifBenchmarkError(f"{case_id} 缺 vulnerable/expected_vulnerable 字段")
        vulnerable = _parse_bool(vuln_raw, label=case_id)
        cwe = sarif_common.normalize_cwe(entry.get("cwe")) or "CWE-Unknown"
        flow_hops = _parse_flow_hops(entry.get("flow_hops"))
        cases.append(
            GroundTruthCase(
                case_id=case_id,
                path=rel_path,
                cwe=cwe,
                vulnerable=vulnerable,
                flow_hops=flow_hops,
            )
        )
    return cases


def load_ground_truth(path: Path) -> list[GroundTruthCase]:
    """加载 CSV 或 JSON 格式真值清单（fail-closed）。"""
    if not path.is_file():
        raise SarifBenchmarkError(f"真值文件不存在: {path}")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _load_csv_truth(path)
    if suffix == ".json":
        return _load_json_truth(path)
    raise SarifBenchmarkError(f"不支持的真值格式（仅支持 .csv/.json）: {path.suffix}")


def cwe_hierarchy_score(
    expected_cwe: str,
    actual_cwes: Iterable[str],
    *,
    strict: bool = False,
) -> tuple[float, str]:
    """计算层级化 CWE 匹配得分：精确 1.0 / 同族父子类 0.5 / 失配 0.0。"""
    exp = sarif_common.normalize_cwe(expected_cwe)
    acts = [sarif_common.normalize_cwe(item) for item in actual_cwes]
    acts = [item for item in acts if item]
    if not exp:
        return (1.0, "unspecified") if acts else (0.0, "mismatch")
    if exp in acts:
        return 1.0, "exact"
    if strict:
        return 0.0, "mismatch"
    exp_family = _CWE_TO_FAMILY.get(exp)
    if exp_family and any(_CWE_TO_FAMILY.get(act) == exp_family for act in acts):
        return 0.5, "family"
    return 0.0, "mismatch"


def _strip_file_scheme(uri: object) -> str:
    text = str(uri or "").strip()
    if text.startswith("file://"):
        text = text[len("file://"):]
    return sarif_common.normalize_uri(text).lstrip("/")


def _extract_cwes_from_meta(
    result: Mapping[str, Any], rule_meta: Mapping[str, Any],
) -> tuple[str, ...]:
    candidates: list[str] = []
    for source in (
        result.get("properties"),
        rule_meta.get("properties"),
    ):
        if isinstance(source, Mapping):
            for key in ("cwe", "cwes"):
                norm = sarif_common.normalize_cwe(source.get(key))
                if norm and norm not in candidates:
                    candidates.append(norm)
            tags = source.get("tags")
            if isinstance(tags, list):
                for tag in tags:
                    norm = sarif_common.normalize_cwe(tag)
                    if norm and norm not in candidates:
                        candidates.append(norm)
    for raw_id in (result.get("ruleId"), rule_meta.get("id")):
        norm = sarif_common.normalize_cwe(raw_id)
        if norm and norm not in candidates:
            candidates.append(norm)
    return tuple(candidates)


def extract_sarif_results(sarif_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """解析并规范化 OASIS SARIF 2.1.0 文档中的全部结果条目。"""
    if not isinstance(sarif_payload, Mapping):
        raise SarifBenchmarkError("SARIF 根节点必须是 JSON 对象")
    runs = sarif_payload.get("runs")
    if not isinstance(runs, list) or not runs:
        raise SarifBenchmarkError("SARIF 缺少非空 runs 数组")

    extracted: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, Mapping):
            raise SarifBenchmarkError("SARIF run 条目必须是对象")
        driver = ((run.get("tool") or {}).get("driver") or {})
        raw_rules = driver.get("rules") or []
        rules_by_id = {
            str(rule.get("id")): rule
            for rule in raw_rules
            if isinstance(rule, Mapping) and rule.get("id")
        }
        raw_results = run.get("results") or []
        if not isinstance(raw_results, list):
            raise SarifBenchmarkError("SARIF run.results 必须是数组")
        for res in raw_results:
            if not isinstance(res, Mapping):
                continue
            rule_id = str(res.get("ruleId") or "")
            rule_meta = rules_by_id.get(rule_id, {})
            uris: list[str] = []
            for loc in res.get("locations") or []:
                if not isinstance(loc, Mapping):
                    continue
                uri = _strip_file_scheme(
                    ((loc.get("physicalLocation") or {}).get("artifactLocation") or {}).get("uri")
                )
                if uri and uri not in uris:
                    uris.append(uri)

            flow_chains: list[list[str]] = []
            for cf in res.get("codeFlows") or []:
                if not isinstance(cf, Mapping):
                    continue
                for tf in cf.get("threadFlows") or []:
                    if not isinstance(tf, Mapping):
                        continue
                    chain: list[str] = []
                    locs = list(tf.get("locations") or [])
                    locs.sort(key=lambda item: int(item.get("executionOrder", 0) or 0))
                    for tfl in locs:
                        if not isinstance(tfl, Mapping):
                            continue
                        loc_obj = tfl.get("location") or {}
                        uri = _strip_file_scheme(
                            ((loc_obj.get("physicalLocation") or {}).get("artifactLocation") or {}).get("uri")
                        )
                        if uri:
                            chain.append(uri)
                    if chain:
                        flow_chains.append(chain)

            extracted.append({
                "rule_id": rule_id,
                "cwes": _extract_cwes_from_meta(res, rule_meta),
                "uris": uris,
                "flow_chains": flow_chains,
            })
    return extracted


def _uri_matches_case(uri: str, case_path: str) -> bool:
    if uri == case_path:
        return True
    if uri.endswith("/" + case_path):
        return True
    # 支持无扩展名真值名（如 BenchProctor Test0001）匹配带扩展名的源文件 Test0001.java
    if "." not in Path(case_path).name:
        uri_no_ext = uri.rsplit(".", 1)[0]
        if uri_no_ext == case_path or uri_no_ext.endswith("/" + case_path):
            return True
    return False


def _ordered_subsequence_match(hops: tuple[str, ...], chain: list[str]) -> tuple[int, bool]:
    """计算 ordered hops 在 chain 中按序命中的跳点数及是否全链命中。"""
    if not hops:
        return 0, True
    hop_idx = 0
    for uri in chain:
        target = hops[hop_idx]
        if _uri_matches_case(uri, target):
            hop_idx += 1
            if hop_idx == len(hops):
                return len(hops), True
    return hop_idx, False


def score_sarif(
    sarif_payload: Mapping[str, Any],
    ground_truth: list[GroundTruthCase],
    *,
    strict_cwe: bool = False,
) -> dict[str, Any]:
    """按混淆矩阵、Youden's J、层级 CWE 与跨文件 codeFlows 评测 SARIF 输出。"""
    if not ground_truth:
        raise SarifBenchmarkError("ground_truth 不能为空")
    results = extract_sarif_results(sarif_payload)

    tp = fp = tn = fn = 0
    raw_fp_findings = 0
    cwe_exact_hits = cwe_family_hits = 0
    cwe_score_sum = 0.0
    flow_cases = flow_exact_hits = 0
    flow_recall_sum = 0.0

    by_cwe_counts: dict[str, dict[str, int]] = {}

    for case in ground_truth:
        matched = [
            res for res in results
            if any(_uri_matches_case(uri, case.path) for uri in res["uris"])
            or any(
                _uri_matches_case(uri, case.path)
                for chain in res["flow_chains"]
                for uri in chain
            )
        ]
        bucket = by_cwe_counts.setdefault(
            case.cwe, {"tp": 0, "fp": 0, "tn": 0, "fn": 0},
        )
        if case.vulnerable:
            if matched:
                tp += 1
                bucket["tp"] += 1
                best_score = 0.0
                best_kind = "mismatch"
                for res in matched:
                    sc, kind = cwe_hierarchy_score(
                        case.cwe, res["cwes"], strict=strict_cwe,
                    )
                    if sc > best_score:
                        best_score = sc
                        best_kind = kind
                cwe_score_sum += best_score
                if best_kind == "exact":
                    cwe_exact_hits += 1
                elif best_kind == "family":
                    cwe_family_hits += 1

                if case.flow_hops:
                    flow_cases += 1
                    best_hits = 0
                    full_ok = False
                    for res in matched:
                        for chain in res["flow_chains"]:
                            hits, ok = _ordered_subsequence_match(case.flow_hops, chain)
                            if hits > best_hits:
                                best_hits = hits
                            if ok:
                                full_ok = True
                    flow_recall_sum += best_hits / len(case.flow_hops)
                    if full_ok:
                        flow_exact_hits += 1
            else:
                fn += 1
                bucket["fn"] += 1
                if case.flow_hops:
                    flow_cases += 1
        else:
            if matched:
                fp += 1
                bucket["fp"] += 1
                raw_fp_findings += len(matched)
            else:
                tn += 1
                bucket["tn"] += 1

    pos = tp + fn
    neg = fp + tn
    tpr = round(tp / pos, 4) if pos > 0 else None
    fpr = round(fp / neg, 4) if neg > 0 else None
    youden_j = round(tpr - fpr, 4) if (tpr is not None and fpr is not None) else None

    by_cwe: dict[str, dict[str, Any]] = {}
    j_values: list[float] = []
    for cwe, counts in sorted(by_cwe_counts.items()):
        c_pos = counts["tp"] + counts["fn"]
        c_neg = counts["fp"] + counts["tn"]
        c_tpr = round(counts["tp"] / c_pos, 4) if c_pos > 0 else None
        c_fpr = round(counts["fp"] / c_neg, 4) if c_neg > 0 else None
        c_j = round(c_tpr - c_fpr, 4) if (c_tpr is not None and c_fpr is not None) else None
        if c_j is not None:
            j_values.append(c_j)
        by_cwe[cwe] = {
            **counts,
            "tpr": c_tpr,
            "fpr": c_fpr,
            "youden_j": c_j,
        }

    macro_youden_j = round(sum(j_values) / len(j_values), 4) if j_values else None
    cwe_accuracy_score = round(cwe_score_sum / tp, 4) if tp > 0 else None

    report: dict[str, Any] = {
        "schema_version": 1,
        "cases_total": len(ground_truth),
        "positive_total": pos,
        "negative_total": neg,
        "sarif_results_total": len(results),
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "raw_fp_findings": raw_fp_findings,
        "tpr": tpr,
        "fpr": fpr,
        "youden_j": youden_j,
        "macro_youden_j": macro_youden_j,
        "cwe_exact_hits": cwe_exact_hits,
        "cwe_family_hits": cwe_family_hits,
        "cwe_accuracy_score": cwe_accuracy_score,
        "strict_cwe": strict_cwe,
        "by_cwe": by_cwe,
    }
    if flow_cases > 0:
        report["flow_metrics"] = {
            "flow_cases_total": flow_cases,
            "flow_exact_hits": flow_exact_hits,
            "exact_flow_rate": round(flow_exact_hits / flow_cases, 4),
            "flow_hop_recall": round(flow_recall_sum / flow_cases, 4),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sarif", type=Path, required=True, help="待评分的 SARIF 2.1.0 文件")
    parser.add_argument("--truth", type=Path, required=True, help="真值清单（.csv 或 .json）")
    parser.add_argument("--strict-cwe", action="store_true", help="禁用 CWE 同族 0.5 分，只认精确 CWE")
    parser.add_argument("--min-youden-j", type=float, default=None, help="最低 Youden's J 门禁")
    parser.add_argument("--max-fpr", type=float, default=None, help="最高 FPR 门禁")
    parser.add_argument("--min-flow-recall", type=float, default=None, help="最低 codeFlows 跳点召回")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    try:
        try:
            sarif_payload = json.loads(args.sarif.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SarifBenchmarkError(f"无法读取 SARIF 文件 {args.sarif}: {exc}") from exc
        ground_truth = load_ground_truth(args.truth)
        metrics = score_sarif(sarif_payload, ground_truth, strict_cwe=args.strict_cwe)
    except SarifBenchmarkError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"[sarif_benchmark] ✗ {exc}", file=sys.stderr)
        return 2

    failures: list[str] = []
    if args.min_youden_j is not None:
        j_val = metrics.get("youden_j")
        if j_val is None or j_val < args.min_youden_j:
            failures.append(f"youden_j={j_val} < {args.min_youden_j}")
    if args.max_fpr is not None:
        fpr_val = metrics.get("fpr")
        if fpr_val is None or fpr_val > args.max_fpr:
            failures.append(f"fpr={fpr_val} > {args.max_fpr}")
    if args.min_flow_recall is not None:
        flow_m = metrics.get("flow_metrics") or {}
        fr = flow_m.get("flow_hop_recall")
        if fr is None or fr < args.min_flow_recall:
            failures.append(f"flow_hop_recall={fr} < {args.min_flow_recall}")

    if args.json:
        print(
            json.dumps(
                {"ok": not failures, "metrics": metrics, "failures": failures},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        tpr_s = f"{metrics['tpr'] * 100:.1f}%" if metrics["tpr"] is not None else "N/A"
        fpr_s = f"{metrics['fpr'] * 100:.1f}%" if metrics["fpr"] is not None else "N/A"
        j_s = f"{metrics['youden_j']:.4f}" if metrics["youden_j"] is not None else "N/A"
        mj_s = f"{metrics['macro_youden_j']:.4f}" if metrics["macro_youden_j"] is not None else "N/A"
        print(
            f"[sarif_benchmark] 用例 {metrics['cases_total']} "
            f"(正 {metrics['positive_total']} / 负 {metrics['negative_total']}) | "
            f"TP={metrics['tp']} FP={metrics['fp']} TN={metrics['tn']} FN={metrics['fn']}"
        )
        print(
            f"  TPR={tpr_s}  FPR={fpr_s}  Youden's J={j_s}  Macro-J={mj_s}  "
            f"CWE精度={metrics['cwe_accuracy_score']}"
        )
        if "flow_metrics" in metrics:
            fm = metrics["flow_metrics"]
            print(
                f"  codeFlows: exact={fm['flow_exact_hits']}/{fm['flow_cases_total']} "
                f"({fm['exact_flow_rate'] * 100:.1f}%), hop_recall={fm['flow_hop_recall']:.4f}"
            )
        for fail in failures:
            print(f"  ✗ {fail}")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
