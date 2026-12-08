"""Persisted screenshot and ARIA baselines for the Web UI audit."""

from __future__ import annotations

import difflib
import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.probes.ui_evidence import CASE_GROUPS, combine_status, screenshot_bytes
from core.probes.ui_visual_diff import CHANNEL_DELTA, MAX_PIXELS
from core.secure_atomic import atomic_write_bytes, atomic_write_json, reject_symlink_components

BASELINE_SCHEMA = "bugx.ui-baseline.v1"


def _cases(manifest: dict) -> list[dict]:
    return [case for group in CASE_GROUPS for case in manifest.get(group, [])
            if case.get("status") == "PASS"]


def _aria(case: dict) -> str:
    evidence = case.get("evidence") or {}
    accessibility = evidence.get("accessibility") or {}
    value = accessibility.get("snapshot")
    return value if isinstance(value, str) else ""


def _browser(manifest: dict) -> dict:
    for case in manifest.get("captures", []):
        browser = case.get("browser")
        if isinstance(browser, dict):
            return browser
    return {}


def _meta(manifest: dict, files: dict[str, str]) -> dict:
    return {
        "schema_version": BASELINE_SCHEMA,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "browser": _browser(manifest),
        "theme": manifest.get("theme"),
        "design_sha256": (manifest.get("design_system") or {}).get("sha256"),
        "viewports": [{"name": case["name"], "viewport": case.get("viewport")}
                      for case in _cases(manifest)],
        "files": files,
    }


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_baseline(manifest: dict, source_dir: Path, baseline_dir: Path) -> dict:
    """Replace the baseline with the current passing captures and ARIA snapshots."""
    source_dir = Path(source_dir).resolve()
    directory = Path(baseline_dir).expanduser().resolve()
    reject_symlink_components(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    files: dict[str, str] = {}
    written = 0
    for case in _cases(manifest):
        name = case["name"]
        if not re_safe_name(name):
            raise ValueError(f"unsafe baseline case name: {name}")
        record, = case["evidence"]["screenshots"]
        image = screenshot_bytes(source_dir, record)
        png = f"captures/{name}.png"
        atomic_write_bytes(directory / png, image, mode=0o600)
        files[png] = hashlib.sha256(image).hexdigest()
        aria = _aria(case).encode("utf-8")
        text = f"aria/{name}.txt"
        atomic_write_bytes(directory / text, aria, mode=0o600)
        files[text] = hashlib.sha256(aria).hexdigest()
        written += 1
    atomic_write_json(directory / "meta.json", _meta(manifest, files), indent=2)
    return {"schema_version": BASELINE_SCHEMA, "status": "PASS" if written else "UNVERIFIED",
            "updated": True, "cases": written, "files": files,
            **({"reason": "no passing captures"} if not written else {})}


def re_safe_name(name: str) -> bool:
    return bool(name) and all(ch.isalnum() or ch in "-_." for ch in name) and ".." not in name


def _read_confined(directory: Path, relative: str, maximum: int) -> bytes:
    if not re_safe_name(relative.replace("/", "")) or "/" not in relative:
        raise ValueError(f"invalid baseline path: {relative}")
    path = directory / relative
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(directory) or path != resolved:
        raise ValueError(f"baseline path escaped its directory: {relative}")
    data = path.read_bytes()
    if len(data) > maximum:
        raise ValueError(f"baseline file exceeds size limit: {relative}")
    return data


def _pixel_ratio(before: bytes, after: bytes) -> tuple[float, int, tuple[int, int]]:
    from PIL import Image, ImageChops

    with Image.open(io.BytesIO(before), formats=("PNG",)) as first:
        with Image.open(io.BytesIO(after), formats=("PNG",)) as second:
            if first.width * first.height > MAX_PIXELS or second.width * second.height > MAX_PIXELS:
                raise ValueError("visual comparison image is too large")
            if first.size != second.size:
                raise ValueError("baseline and current screenshot dimensions differ")
            left, right = first.convert("RGB"), second.convert("RGB")
            red, green, blue = ImageChops.difference(left, right).split()
            delta = ImageChops.lighter(ImageChops.lighter(red, green), blue)
            mask = delta.point([0] * (CHANNEL_DELTA + 1) + [255] * (255 - CHANNEL_DELTA))
            changed = mask.histogram()[255]
            return changed / (mask.width * mask.height), changed, mask.size


def _aria_diff(before: str, after: str) -> list[str]:
    if before == after:
        return []
    diff = difflib.unified_diff(before.splitlines(), after.splitlines(),
                                fromfile="baseline", tofile="current", n=1, lineterm="")
    return list(diff)[:40]


def compare_baseline(manifest: dict, source_dir: Path, baseline_dir: Path,
                     max_ratio: float = 0.001) -> dict:
    """Compare current passing captures with a saved baseline."""
    source_dir = Path(source_dir).resolve()
    directory = Path(baseline_dir).expanduser().resolve()
    reject_symlink_components(directory)
    meta_path = directory / "meta.json"
    if not meta_path.is_file():
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": "baseline is missing"}
    try:
        meta = json.loads(meta_path.read_bytes())
    except (OSError, ValueError) as exc:
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": f"baseline metadata is invalid: {exc}"}
    if meta.get("schema_version") != BASELINE_SCHEMA:
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": "baseline schema is not supported"}
    if meta.get("browser") != _browser(manifest):
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": "baseline browser identity differs"}
    if meta.get("theme") != manifest.get("theme"):
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": "baseline theme differs"}
    design = (manifest.get("design_system") or {}).get("sha256")
    if meta.get("design_sha256") != design:
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": "baseline design contract differs"}
    files = meta.get("files")
    if not isinstance(files, dict):
        return {"schema_version": BASELINE_SCHEMA, "status": "UNVERIFIED",
                "reason": "baseline file manifest is missing"}
    cases = []
    for case in _cases(manifest):
        name = case["name"]
        receipt: dict[str, Any] = {"name": name, "status": "UNVERIFIED"}
        try:
            record, = case["evidence"]["screenshots"]
            current = screenshot_bytes(source_dir, record)
            png = f"captures/{name}.png"
            before = _read_confined(directory, png, 20 * 1024 * 1024)
            if files.get(png) != hashlib.sha256(before).hexdigest():
                raise ValueError("baseline screenshot digest does not match meta.json")
            ratio, changed, size = _pixel_ratio(before, current)
            text = f"aria/{name}.txt"
            previous_aria = _read_confined(directory, text, 2 * 1024 * 1024).decode("utf-8")
            if files.get(text) != hashlib.sha256(previous_aria.encode()).hexdigest():
                raise ValueError("baseline ARIA digest does not match meta.json")
            diff = _aria_diff(previous_aria, _aria(case))
            receipt.update(changed_ratio=ratio, changed_pixels=changed, size=list(size),
                           aria_changed=bool(diff), aria_diff=diff,
                           status="FAIL" if ratio > max_ratio else
                           "UNVERIFIED" if diff else "PASS")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            receipt["reason"] = str(exc).splitlines()[0][:240]
        cases.append(receipt)
    return {
        "schema_version": BASELINE_SCHEMA,
        "status": combine_status([case["status"] for case in cases]),
        "max_changed_ratio": max_ratio,
        "channel_delta": CHANNEL_DELTA,
        "cases": cases,
        **({"reason": "no passing captures"} if not cases else {}),
    }
