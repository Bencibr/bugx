"""Summarize and verify Web UI audit receipts."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

from core.probes.ui_accessibility import AXE_SHA256, AXE_VERSION
from core.probes.ui_contract import CHECK_DEFAULTS, STATES
from core.probes.ui_storybook import STORY_ROOT, verify_story_url
from core.secure_atomic import atomic_write_json

MANIFEST_SCHEMA = "bugx.ui-audit.v4"
EVIDENCE_SCHEMA = "bugx.ui-evidence.v1"
CASE_GROUPS = ("captures", "journeys", "keyboard_journeys")
STATUSES = ("FAIL", "BLOCKED", "UNVERIFIED", "PASS")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def combine_status(statuses: list[str]) -> str:
    if not statuses or any(status not in STATUSES for status in statuses):
        return "UNVERIFIED"
    return next(value for value in STATUSES if value in statuses)


def _check(status: str, group: str, message: str) -> dict:
    return {"status": status, "evidence": f"manifest.json#{group}", "message": message}


def _extra_status(inspected: list[dict], name: str) -> str:
    values = []
    for row in inspected:
        extras = row.get("extras")
        value = extras.get(name) if isinstance(extras, dict) else None
        if not isinstance(value, dict):
            continue
        values.append(value.get("status", "UNVERIFIED"))
    return combine_status(values) if values else "UNVERIFIED"


def _layout_status(inspected: list[dict]) -> str:
    values = []
    for row in inspected:
        layout = row.get("layout")
        if not isinstance(layout, dict):
            values.append("UNVERIFIED")
            continue
        values.append("FAIL" if layout.get("clipped") else "PASS")
    return combine_status(values) if values else "UNVERIFIED"


def _census_status(inspected: list[dict]) -> str:
    values = []
    for row in inspected:
        census = row.get("census")
        values.append(census.get("status", "UNVERIFIED")
                      if isinstance(census, dict) else "UNVERIFIED")
    return combine_status(values) if values else "UNVERIFIED"


def _target_status(cases: list[dict]) -> str:
    values = []
    for row in cases:
        if row.get("status") == "BLOCKED":
            values.append("BLOCKED")
            continue
        axe = (row.get("inspection") or {}).get("axe") or {}
        target = axe.get("target_size")
        values.append(target.get("status", "UNVERIFIED") if isinstance(target, dict) else "UNVERIFIED")
    return combine_status(values) if values else "UNVERIFIED"


def _cross_page(manifest: dict) -> dict | None:
    crawl = manifest.get("crawl")
    if not crawl:
        return None
    health = combine_status([row.get("status", "UNVERIFIED") for row in crawl])
    tokens: dict[str, set[str]] = {}
    missing = False
    for row in crawl:
        for check in ((row.get("inspection") or {}).get("tokens") or []):
            name = check.get("id")
            actual = check.get("actual")
            if not name:
                continue
            if not actual:
                missing = True
                continue
            tokens.setdefault(name, set()).add(actual)
    drift = sorted(name for name, values in tokens.items() if len(values) > 1)
    status = "FAIL" if drift else combine_status([health, "UNVERIFIED"] if missing else [health])
    return {"status": status, "pages": len(crawl), "token_drift": drift,
            "token_missing": missing, "checked_tokens": len(tokens)}


def summarize_ui(manifest: dict) -> dict:
    """Derive audit statuses from the recorded browser observations."""
    captures = manifest["captures"]
    journeys = manifest["journeys"]
    keyboard = manifest["keyboard_journeys"]
    rules = manifest["design_rules"]
    config = rules.get("checks") or CHECK_DEFAULTS
    inspected = [row["inspection"] for row in captures if row["status"] == "PASS"]
    availability = [row["status"] for row in captures if row["status"] != "PASS"]
    contrasts = [row["text_contrast"]["status"] for row in inspected]
    contrasts.extend(check["status"] for row in inspected for check in row["non_text_contrast"])
    if not rules["contrast"]:
        contrasts.append("UNVERIFIED")
    layouts = [check["status"] for row in inspected for check in row["anchors"]]
    layouts.extend("FAIL" if row["horizontal_overflow_px"] > 1 else "PASS" for row in inspected)
    if not rules["reflow"]:
        layouts.append("UNVERIFIED")
    if not rules.get("zoom", True):
        layouts.append("UNVERIFIED")
    states = {
        state: combine_status([row["status"] for row in journeys if row["state"] == state])
        for state in STATES
    }
    a11y = []
    for row in captures + journeys + keyboard:
        if row["status"] == "BLOCKED":
            a11y.append("BLOCKED")
        else:
            a11y.append(row["inspection"]["axe"]["status"])
            if not row["evidence"]["accessibility"]["snapshot"]:
                a11y.append("UNVERIFIED")
    checks = {
        "keyboard-focus": _check(
            combine_status([row["status"] for row in keyboard]), "keyboard_journeys",
            "Declared keyboard traversal, focused target and visible indicator changes."),
        "aria-tree": _check(combine_status(a11y), "captures",
                            "ARIA snapshots and automated axe-core rules in rendered cases."),
        "contrast": _check(combine_status(availability + contrasts), "captures",
                           "Viewport text and declared control/focus color pairs."),
        "reflow-zoom": _check(combine_status(availability + layouts), "captures",
                              "Breakpoints, native 200%/400% zoom, overflow and declared anchors."),
        "state-feedback": _check(combine_status(list(states.values())), "journeys",
                                 "Declared loading, error, empty and disabled journeys."),
        "target-size": _check(_target_status(captures + journeys + keyboard), "captures",
                              "WCAG 2.2 2.5.8 target size and spacing exceptions from axe-core."),
        "text-spacing": _check(_extra_status(inspected, "text_spacing"), "captures",
                               "WCAG 1.4.12 text spacing without new clipping or overflow."),
        "text-resize": _check(_extra_status(inspected, "text_resize"), "captures",
                              "WCAG 1.4.4 text resized to 200% without new loss of content."),
        "forced-colors": _check(_extra_status(inspected, "forced_colors"), "captures",
                                "Declared anchors remain visible under forced-colors emulation."),
        "layout-integrity": _check(_layout_status(inspected), "captures",
                                   "Visible text is not hard-clipped by hidden or clip overflow."),
    }
    if config.get("pseudo_locale"):
        checks["pseudo-locale"] = _check(
            _extra_status(inspected, "pseudo_locale"), "captures",
            "Pseudo-localized text expansion does not introduce new clipping or overflow.")
    fuzz = manifest.get("fuzz")
    if isinstance(fuzz, dict) and fuzz.get("status") not in (None, "SKIPPED"):
        checks["ui-fuzz"] = _check(fuzz.get("status", "UNVERIFIED"), "fuzz",
                                   "Seeded monkey actions preserve page errors, origin and layout invariants.")
    cross = _cross_page(manifest)
    if cross is not None:
        checks["cross-page"] = _check(cross["status"], "crawl",
                                      "Crawled pages stay healthy and share declared design tokens.")
    if config.get("census"):
        checks["style-census"] = _check(
            _census_status(inspected), "captures",
            "Visible text, palette and spacing stay within the declared census.")
    design = combine_status(availability + [
        row["status"] for item in inspected for row in item["tokens"] + item["components"]
    ])
    signals = next((row.get("signals") for row in inspected if row.get("signals")), None)
    if isinstance(signals, dict):
        limits = config.get("signals") or CHECK_DEFAULTS["signals"]
        signal_status = "PASS" if (
            signals.get("status") != "BLOCKED" and signals.get("lcp_ms", 0) > 0
            and signals.get("cls", 0) <= limits["cls_max"]
            and signals.get("lcp_ms", 0) <= limits["lcp_max_ms"]
        ) else "UNVERIFIED"
        signals = {**signals, "status": signal_status, "limits": limits}
    motion = next((row.get("extras", {}).get("motion") for row in inspected
                   if isinstance(row.get("extras"), dict) and row["extras"].get("motion")), None)
    return {
        "status": combine_status([design, *(row["status"] for row in checks.values())]),
        "design_system": {"status": design, "path": rules["path"], "sha256": rules["sha256"],
                          **({"token_source": rules["token_source"]} if rules.get("token_source") else {})},
        "state_status": states,
        "dynamic_evidence": {"checks": checks},
        **({"ux_signals": signals} if signals else {}),
        **({"motion": motion} if isinstance(motion, dict) else {}),
        **({"breakpoints": manifest["breakpoints"]} if manifest.get("breakpoints") else {}),
        **({"cross_page": cross} if cross is not None else {}),
    }


def make_manifest(*, root: Path, url: str, theme: str, rules: dict, planned: dict,
                  captures: list[dict], journeys: list[dict], keyboard: list[dict],
                  crawl: list[dict] | None = None, fuzz: dict | None = None,
                  breakpoints: dict | None = None) -> dict:
    manifest = {
        "schema_version": MANIFEST_SCHEMA, "run_id": uuid4().hex, "project_root": str(root.resolve()),
        "url": url, "theme": theme, "design_rules": rules, "planned_cases": planned,
        "captures": captures, "journeys": journeys, "keyboard_journeys": keyboard,
        **({"crawl": crawl} if crawl is not None else {}),
        **({"fuzz": fuzz} if fuzz is not None else {}),
        **({"breakpoints": breakpoints} if breakpoints is not None else {}),
    }
    return {**manifest, **summarize_ui(manifest)}


def _bounded_bytes(path: Path, maximum: int) -> bytes:
    if not path.is_file():
        raise ValueError(f"expected an evidence file: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError(f"evidence file exceeds size limit: {path.name}")
    return data


def _artifact_path(directory: Path, raw: str) -> Path:
    if not isinstance(raw, str):
        raise ValueError("evidence artifact path must be text")
    path = directory / raw
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(directory) or path != resolved:
        raise ValueError("evidence artifact must be inside the receipt directory without symlinks")
    return resolved


def screenshot_bytes(directory: Path, record: dict) -> bytes:
    """Read a confined PNG and verify its recorded content hash."""
    path = _artifact_path(directory.resolve(), record["path"])
    data = _bounded_bytes(path, 20 * 1024 * 1024)
    if not data.startswith(PNG_MAGIC) or hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise ValueError(f"invalid screenshot or SHA-256 mismatch: {path.name}")
    return data


def _verify_cases(manifest: dict, directory: Path) -> None:
    if not manifest["captures"]:
        raise ValueError("UI manifest has no viewport captures")
    names = set()
    for group in CASE_GROUPS:
        cases = manifest[group]
        if not isinstance(cases, list) or len(cases) > 32:
            raise ValueError(f"invalid UI case list: {group}")
        if [case["name"] for case in cases] != manifest["planned_cases"][group]:
            raise ValueError(f"UI case plan and receipts differ: {group}")
        for case in cases:
            if case["name"] in names or case["status"] not in STATUSES:
                raise ValueError("duplicate UI case or invalid status")
            names.add(case["name"])
            if case["status"] == "BLOCKED":
                continue
            width, height = (case["viewport"][key] for key in ("width", "height"))
            if type(width) is not int or type(height) is not int or min(width, height) <= 0:
                raise ValueError(f"invalid viewport: {case['name']}")
            if not case["url"] or not case["browser"]["version"]:
                raise ValueError(f"missing browser identity: {case['name']}")
            record, = case["evidence"]["screenshots"]
            image = screenshot_bytes(directory, record)
            size = tuple(int.from_bytes(image[index:index + 4], "big") for index in (16, 20))
            if len(image) < 24 or size != (width, height):
                raise ValueError(f"PNG and browser viewport dimensions disagree: {case['name']}")
            inspection = case["inspection"]
            axe = inspection["axe"]
            if "story" in case:
                verify_story_url(case["url"], case["story"])
                if axe.get("scope") != STORY_ROOT:
                    raise ValueError(f"axe-core scope does not match Storybook canvas: {case['name']}")
            if axe["version"] != AXE_VERSION or axe["sha256"] != AXE_SHA256:
                raise ValueError(f"unrecognized axe-core receipt: {case['name']}")
            if axe["status"] != "BLOCKED":
                other_violations = [rule for rule in axe["violations"]
                                    if rule.get("id") != "target-size"]
                other_incomplete = [rule for rule in axe["incomplete"]
                                    if rule.get("id") != "target-size"]
                expected_axe = "FAIL" if other_violations else (
                    "UNVERIFIED" if other_incomplete or not axe["passed_rules"] else "PASS"
                )
                if axe["status"] != expected_axe:
                    raise ValueError(f"axe-core outcome and observations disagree: {case['name']}")
            target = axe.get("target_size")
            if not isinstance(target, dict):
                raise ValueError(f"target-size receipt is missing: {case['name']}")
            if axe["status"] == "BLOCKED":
                if target.get("status") != "BLOCKED":
                    raise ValueError(f"target-size receipt is missing: {case['name']}")
            else:
                expected_target = "FAIL" if target.get("violations") else (
                    "UNVERIFIED" if target.get("incomplete") else "PASS")
                if target.get("status") != expected_target:
                    raise ValueError(f"target-size outcome and observations disagree: {case['name']}")
            if group == "captures":
                layout = inspection.get("layout")
                if not isinstance(layout, dict) or not isinstance(layout.get("clipped"), list):
                    raise ValueError(f"layout observation is missing: {case['name']}")
                census_rules = ((manifest.get("design_rules") or {}).get("checks") or {}).get("census")
                census = inspection.get("census")
                if census_rules:
                    if not isinstance(census, dict) or census.get("status") not in STATUSES:
                        raise ValueError(f"census receipt is missing: {case['name']}")
                    samples = census.get("samples")
                    if not isinstance(samples, dict) or any(
                        type(samples.get(name)) is not int for name in ("text", "color", "spacing")
                    ):
                        raise ValueError(f"census samples are invalid: {case['name']}")
                    if (
                        type(census.get("failure_count")) is not int
                        or type(census.get("unknown_count")) is not int
                        or type(census.get("scanned")) is not int
                        or type(census.get("truncated")) is not bool
                        or not isinstance(census.get("failures"), list)
                        or not isinstance(census.get("unknown"), list)
                    ):
                        raise ValueError(f"census observations are invalid: {case['name']}")
                    expected_census = "FAIL" if census["failure_count"] else (
                        "UNVERIFIED" if census["unknown_count"] or census["truncated"]
                        or not census["scanned"] else "PASS")
                    if census["status"] != expected_census:
                        raise ValueError(f"census outcome and observations disagree: {case['name']}")
                elif census is not None:
                    raise ValueError(f"undeclared census observation: {case['name']}")
            if group == "keyboard_journeys":
                steps = [step["status"] for step in inspection["steps"]]
                if len(steps) != inspection["planned_steps"]:
                    steps.append("UNVERIFIED")
                if case["status"] != combine_status(steps):
                    raise ValueError(f"keyboard outcome and steps disagree: {case['name']}")
            elif group == "journeys":
                assertions = inspection["assertions"]
                expected = "PASS" if assertions and all(row["passed"] is True for row in assertions) else "FAIL"
                if case["status"] != expected:
                    raise ValueError(f"state outcome and assertions disagree: {case['name']}")


def _verify_crawl(manifest: dict, directory: Path) -> None:
    crawl = manifest.get("crawl")
    if crawl is None:
        return
    if not isinstance(crawl, list) or len(crawl) > 10:
        raise ValueError("invalid crawl case list")
    planned = (manifest.get("planned_cases") or {}).get("crawl")
    if not isinstance(planned, list) or [case["name"] for case in crawl] != planned:
        raise ValueError("crawl case plan and receipts differ")
    for case in crawl:
        if case.get("status") not in STATUSES:
            raise ValueError("invalid crawl case status")
        if case["status"] == "BLOCKED":
            continue
        width, height = (case["viewport"][key] for key in ("width", "height"))
        if type(width) is not int or type(height) is not int or min(width, height) <= 0:
            raise ValueError(f"invalid crawl viewport: {case['name']}")
        if not case.get("url") or not case["browser"]["version"]:
            raise ValueError(f"missing crawl identity: {case['name']}")
        record, = case["evidence"]["screenshots"]
        image = screenshot_bytes(directory, record)
        size = tuple(int.from_bytes(image[index:index + 4], "big") for index in (16, 20))
        if len(image) < 24 or size != (width, height):
            raise ValueError(f"crawl PNG and viewport disagree: {case['name']}")
        inspection = case.get("inspection") or {}
        axe = inspection.get("axe") or {}
        if axe.get("version") != AXE_VERSION or axe.get("sha256") != AXE_SHA256:
            raise ValueError(f"unrecognized crawl axe receipt: {case['name']}")
        if axe.get("status") != "BLOCKED":
            other_violations = [rule for rule in axe.get("violations", [])
                                if rule.get("id") != "target-size"]
            other_incomplete = [rule for rule in axe.get("incomplete", [])
                                if rule.get("id") != "target-size"]
            expected = "FAIL" if other_violations else (
                "UNVERIFIED" if other_incomplete or not axe.get("passed_rules") else "PASS")
            if axe.get("status") != expected:
                raise ValueError(f"crawl axe outcome disagrees: {case['name']}")
        target = axe.get("target_size")
        if not isinstance(target, dict):
            raise ValueError(f"crawl target-size receipt is missing: {case['name']}")


def _verify_optional_sections(manifest: dict) -> None:
    fuzz = manifest.get("fuzz")
    if fuzz is not None:
        if not isinstance(fuzz, dict) or fuzz.get("status") not in {*STATUSES, "SKIPPED"}:
            raise ValueError("invalid fuzz receipt")
        if fuzz.get("status") == "FAIL" and not fuzz.get("failures"):
            raise ValueError("fuzz failure has no step evidence")
    breakpoints = manifest.get("breakpoints")
    if breakpoints is not None:
        if not isinstance(breakpoints, dict):
            raise ValueError("invalid breakpoint receipt")
        widths = breakpoints.get("widths", [])
        if not isinstance(widths, list) or len(widths) > 12 or any(
                type(width) is not int or not 240 <= width <= 2560 for width in widths):
            raise ValueError("invalid breakpoint widths")


def write_ui_evidence(directory: Path, manifest: dict) -> None:
    """Publish one hashed manifest and its companion evidence reference."""
    directory = directory.resolve()
    _verify_cases(manifest, directory)
    _verify_crawl(manifest, directory)
    _verify_optional_sections(manifest)
    path = directory / "manifest.json"
    atomic_write_json(path, manifest)
    atomic_write_json(directory / "dynamic-evidence.json", {
        "schema_version": EVIDENCE_SCHEMA, "run_id": manifest["run_id"],
        "manifest": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    })


def load_ui_evidence(evidence: Path, root: Path) -> dict:
    """Verify the exact manifest, project, case coverage and screenshot digests."""
    directory = evidence.parent.resolve()
    reference = json.loads(_bounded_bytes(evidence, 32 * 1024))
    if (not isinstance(reference, dict) or reference.get("schema_version") != EVIDENCE_SCHEMA
            or reference.get("manifest") != "manifest.json"):
        raise ValueError("dynamic evidence must be a versioned UI manifest reference")
    path = _artifact_path(directory, reference["manifest"])
    raw = _bounded_bytes(path, 32 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != reference.get("sha256"):
        raise ValueError("UI manifest SHA-256 mismatch")
    manifest = json.loads(raw)
    run_id = manifest.get("run_id")
    if (manifest.get("schema_version") != MANIFEST_SCHEMA or not isinstance(run_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", run_id) or reference.get("run_id") != run_id):
        raise ValueError("UI run identity mismatch")
    if manifest.get("project_root") != str(root.resolve()):
        raise ValueError("UI evidence is for a different project root")
    _verify_cases(manifest, directory)
    _verify_crawl(manifest, directory)
    _verify_optional_sections(manifest)
    verified = summarize_ui(manifest)["dynamic_evidence"]
    if verified != manifest.get("dynamic_evidence"):
        raise ValueError("UI check summary disagrees with browser observations")
    return verified["checks"]
