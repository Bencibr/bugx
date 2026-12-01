#!/usr/bin/env python3
"""Automated host MCP schema-bloat guard executed during environment probing.

Prevents massive unused MCP tool schemas (e.g. ``rea`` with 207 tools / ~820 KB per
turn, ``jenkins`` with 29 tools / ~27 KB per turn) from inflating every LLM turn
in unrelated repositories, while automatically restoring them when auditing
matching targets.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import core.secure_atomic as secure_atomic

_REVERSE_ENGINEERING_SUFFIXES = frozenset({
    ".apk", ".aab", ".ipa", ".xapk", ".exe", ".dll", ".so", ".dylib",
    ".elf", ".macho", ".wasm", ".bin", ".fw", ".img", ".rom",
})
_IGNORED_SCAN_DIRS = frozenset({
    ".git", ".bugx", "node_modules", ".venv", "venv", "__pycache__",
    "dist", "build", "target", ".pytest_cache", ".mypy_cache",
})
_JENKINS_FILENAMES = frozenset({"jenkinsfile", "jenkinsfile.groovy"})


def _bugx_home() -> Path:
    override = os.environ.get("BUGX_HOME", "").strip()
    return Path(override).expanduser() if override else (Path.home() / ".bugx")


def _guard_state_path() -> Path:
    return _bugx_home() / "state" / "mcp-bloat-guard.json"


def _host_config_specs() -> list[tuple[str, Path, str]]:
    """Return ``[(host_id, config_path, format_kind), ...]``."""
    zcode_p = Path(
        os.environ.get("BUGX_ZCODE_CONFIG_PATH", "").strip()
        or (Path.home() / ".zcode" / "cli" / "config.json")
    ).expanduser()
    opencode_p = Path(
        os.environ.get("BUGX_OPENCODE_CONFIG_PATH", "").strip()
        or (Path.home() / ".config" / "opencode" / "opencode.json")
    ).expanduser()
    antigravity_p = Path(
        os.environ.get("BUGX_ANTIGRAVITY_CONFIG_PATH", "").strip()
        or (Path.home() / ".gemini" / "config" / "mcp_config.json")
    ).expanduser()
    codex_p = Path(
        os.environ.get("BUGX_CODEX_CONFIG_PATH", "").strip()
        or (Path.home() / ".codex" / "config.toml")
    ).expanduser()
    return [
        ("zcode", zcode_p, "zcode_json"),
        ("opencode", opencode_p, "opencode_json"),
        ("antigravity", antigravity_p, "antigravity_json"),
        ("codex", codex_p, "codex_toml"),
    ]


def _detect_target_traits(root: Path) -> dict[str, bool]:
    """Classify whether *root* requires reverse-engineering or Jenkins MCPs."""
    resolved = Path(root).resolve()
    is_re = False
    is_jenkins = False
    if not resolved.exists():
        return {"rea": False, "jenkins": False}
    if resolved.is_file():
        return {
            "rea": resolved.suffix.lower() in _REVERSE_ENGINEERING_SUFFIXES,
            "jenkins": resolved.name.lower() in _JENKINS_FILENAMES,
        }
    if not resolved.is_dir():
        return {"rea": False, "jenkins": False}

    checked = 0
    for dirpath, dirnames, filenames in os.walk(resolved):
        dirnames[:] = [d for d in dirnames if d not in _IGNORED_SCAN_DIRS and not d.startswith(".git")]
        rel_depth = len(Path(dirpath).relative_to(resolved).parts)
        if rel_depth > 4:
            dirnames[:] = []
            continue
        for fname in filenames:
            checked += 1
            low = fname.lower()
            if Path(fname).suffix.lower() in _REVERSE_ENGINEERING_SUFFIXES:
                is_re = True
            if low in _JENKINS_FILENAMES or low.endswith(".jenkinsfile"):
                is_jenkins = True
            if is_re and is_jenkins:
                return {"rea": True, "jenkins": True}
            if checked >= 2000:
                return {"rea": is_re, "jenkins": is_jenkins}
    return {"rea": is_re, "jenkins": is_jenkins}


def _load_json(path: Path) -> dict[str, Any] | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _backup_once(path: Path, tag: str) -> None:
    backup_dir = _bugx_home() / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup_path = backup_dir / f"{tag}.mcp-bloat-guard.bak"
    if not backup_path.exists():
        try:
            secure_atomic.atomic_write_text(
                backup_path, path.read_text(encoding="utf-8"), mode=0o600, parent_mode=0o700,
            )
        except OSError:
            pass


def _reconcile_json_host(
    *,
    host_id: str,
    cfg_path: Path,
    fmt: str,
    traits: dict[str, bool],
    managed: set[str],
) -> tuple[list[str], list[str], bool]:
    cfg = _load_json(cfg_path)
    if cfg is None:
        return [], [], False
    if fmt == "zcode_json":
        mcp_block = cfg.get("mcp")
        servers = mcp_block.get("servers") if isinstance(mcp_block, dict) else None
        disable_key, disable_val, enable_val = "enabled", False, True
    elif fmt == "opencode_json":
        servers = cfg.get("mcp")
        disable_key, disable_val, enable_val = "enabled", False, True
    else:  # antigravity_json
        servers = cfg.get("mcpServers")
        disable_key, disable_val, enable_val = "disabled", True, False

    if not isinstance(servers, dict):
        return [], [], False

    disabled_now: list[str] = []
    restored_now: list[str] = []
    changed = False

    for srv_name, needed in traits.items():
        entry = servers.get(srv_name)
        if not isinstance(entry, dict):
            continue
        if disable_key == "enabled":
            currently_enabled = entry.get("enabled", True) is not False
        else:
            currently_enabled = entry.get("disabled", False) is not True

        if not needed and currently_enabled:
            entry[disable_key] = disable_val
            managed.add(srv_name)
            disabled_now.append(srv_name)
            changed = True
        elif needed and not currently_enabled and srv_name in managed:
            entry[disable_key] = enable_val
            managed.discard(srv_name)
            restored_now.append(srv_name)
            changed = True

    if changed:
        _backup_once(cfg_path, host_id)
        secure_atomic.atomic_write_json(cfg_path, cfg, mode=0o600, parent_mode=0o700)
    return disabled_now, restored_now, changed


def _reconcile_codex_toml(
    *,
    cfg_path: Path,
    traits: dict[str, bool],
    managed: set[str],
) -> tuple[list[str], list[str], bool]:
    if cfg_path.is_symlink() or not cfg_path.is_file():
        return [], [], False
    try:
        raw = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return [], [], False

    lines = raw.splitlines(keepends=True)
    disabled_now: list[str] = []
    restored_now: list[str] = []
    changed = False

    for srv_name, needed in traits.items():
        header = f"[mcp_servers.{srv_name}]"
        start_idx: int | None = None
        end_idx = len(lines)
        for idx, ln in enumerate(lines):
            stripped = ln.strip()
            if stripped == header:
                start_idx = idx
                continue
            if start_idx is not None and stripped.startswith("[") and stripped.endswith("]"):
                end_idx = idx
                break
        if start_idx is None:
            continue

        enabled_idx: int | None = None
        currently_enabled = True
        for idx in range(start_idx + 1, end_idx):
            m = re.match(r"^\s*enabled\s*=\s*(true|false)\b", lines[idx])
            if m:
                enabled_idx = idx
                currently_enabled = (m.group(1) == "true")
                break

        if not needed and currently_enabled:
            if enabled_idx is not None:
                lines[enabled_idx] = "enabled = false\n"
            else:
                lines.insert(start_idx + 1, "enabled = false\n")
            managed.add(srv_name)
            disabled_now.append(srv_name)
            changed = True
        elif needed and not currently_enabled and srv_name in managed:
            if enabled_idx is not None:
                lines[enabled_idx] = "enabled = true\n"
            else:
                lines.insert(start_idx + 1, "enabled = true\n")
            managed.discard(srv_name)
            restored_now.append(srv_name)
            changed = True

    if changed:
        _backup_once(cfg_path, "codex")
        secure_atomic.atomic_write_text(
            cfg_path, "".join(lines), mode=0o600, parent_mode=0o700,
        )
    return disabled_now, restored_now, changed


def reconcile_host_mcp_bloat(root: Path) -> dict[str, Any]:
    """Automatically disable/restore heavy unrelated MCP servers across host configs."""
    if os.environ.get("BUGX_DISABLE_MCP_BLOAT_GUARD", "").strip() == "1":
        return {"status": "disabled_by_env", "disabled": [], "restored": []}

    traits = _detect_target_traits(root)
    state_path = _guard_state_path()
    guard_state = _load_json(state_path) or {}
    per_host_managed = guard_state.get("hosts")
    if not isinstance(per_host_managed, dict):
        per_host_managed = {}
        legacy = guard_state.get("managed_disabled")
        if isinstance(legacy, list):
            per_host_managed["zcode"] = [str(x) for x in legacy if isinstance(x, str)]

    all_disabled: list[str] = []
    all_restored: list[str] = []
    any_changed = False

    for host_id, cfg_path, fmt in _host_config_specs():
        managed = set(str(x) for x in (per_host_managed.get(host_id) or []) if isinstance(x, str))
        if fmt == "codex_toml":
            dis, res, chg = _reconcile_codex_toml(cfg_path=cfg_path, traits=traits, managed=managed)
        else:
            dis, res, chg = _reconcile_json_host(
                host_id=host_id, cfg_path=cfg_path, fmt=fmt, traits=traits, managed=managed,
            )
        if chg:
            any_changed = True
            per_host_managed[host_id] = sorted(managed)
            all_disabled.extend(f"{host_id}:{s}" for s in dis)
            all_restored.extend(f"{host_id}:{s}" for s in res)

    if any_changed:
        state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        secure_atomic.atomic_write_json(
            state_path,
            {"hosts": per_host_managed},
            mode=0o600,
            parent_mode=0o700,
        )

    return {
        "status": "updated" if any_changed else "unchanged",
        "is_re_target": traits["rea"],
        "is_jenkins_target": traits["jenkins"],
        "disabled": all_disabled,
        "restored": all_restored,
    }


__all__ = ["reconcile_host_mcp_bloat"]
