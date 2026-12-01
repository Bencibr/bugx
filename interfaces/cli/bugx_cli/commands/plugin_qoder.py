from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from .. import __version__
from ..common import (
    CliError,
    _assert_no_symlink_components,
    _atomic_write_global_file,
    _backup_host_resource,
    _i18n_exc,
    _i18n_prompt,
    _resolve_locale_name,
    asset_root,
)
from ..host_adapters import (
    QODER_WORKER_INSTALL_PATH,
    get_adapter,
    render_qoder_agent_entry,
    render_qoder_worker_entry,
)


def _qoder_user_agents_dir() -> Path:
    """Return the user-level Qoder agents directory (~/.qoder/agents)."""
    override = os.environ.get("BUGX_QODER_USER_AGENTS_DIR")
    if override:
        return Path(os.path.abspath(str(Path(override).expanduser())))
    return Path(os.path.abspath(str(Path.home() / ".qoder" / "agents")))


def _qoder_user_skills_dir() -> Path:
    """Return the user-level Qoder skills directory (~/.qoder/skills)."""
    override = os.environ.get("BUGX_QODER_USER_SKILLS_DIR")
    if override:
        return Path(os.path.abspath(str(Path(override).expanduser())))
    return Path(os.path.abspath(str(Path.home() / ".qoder" / "skills")))


def _qoder_user_plugins_dir() -> Path:
    """Return the user-level Qoder plugins directory (~/.qoder/plugins)."""
    override = os.environ.get("BUGX_QODER_USER_PLUGINS_DIR")
    if override:
        return Path(os.path.abspath(str(Path(override).expanduser())))
    return Path(os.path.abspath(str(Path.home() / ".qoder" / "plugins")))


def _qoder_user_settings_path() -> Path:
    """Return the user-level Qoder settings path (~/.qoder/settings.json)."""
    override = os.environ.get("BUGX_QODER_USER_SETTINGS_PATH")
    if override:
        return Path(os.path.abspath(str(Path(override).expanduser())))
    return Path(os.path.abspath(str(Path.home() / ".qoder" / "settings.json")))


def _qoder_user_mcp_path() -> Path:
    """Return the user-level Qoder MCP path (~/.qoder/mcp.json)."""
    override = os.environ.get("BUGX_QODER_USER_MCP_PATH")
    if override:
        return Path(os.path.abspath(str(Path(override).expanduser())))
    return Path(os.path.abspath(str(Path.home() / ".qoder" / "mcp.json")))


def _qoder_user_plugin_cache_dir() -> Path:
    """Return the user-level Qoder plugin cache directory (~/.qoder/plugins/cache/bugx-agent/bugx)."""
    override = os.environ.get("BUGX_QODER_USER_PLUGIN_CACHE_DIR")
    if override:
        return Path(os.path.abspath(str(Path(override).expanduser())))
    return Path(os.path.abspath(str(Path.home() / ".qoder" / "plugins" / "cache" / "bugx-agent" / "bugx")))


def _qoder_user_agent_boundary(*, locale: str | None = None) -> str:
    """用户级智能体与插件入口共用的跨项目边界段。"""
    loc = _resolve_locale_name(locale)
    boundary = _i18n_prompt(
        "plugin.qoder_user_agent_boundary",
        "## 用户级智能体与插件边界（跨项目形态专用）\n\n"
        "本入口安装为 Qoder 用户级资产（`~/.qoder/`，"
        "跨工作区全局可用）。"
        "当前项目尚未完成 BugX 初始化时，使用 `bugx engine path --name bugx-runtime-contract.md` "
        "读取全局协议；"
        "先运行 `bugx install --root . --agent qoder --non-interactive` 安装工作区配置与 MCP，"
        "再开始审计；不得在未初始化项目上凭空执行协议步骤，也不得把本入口当成 "
        "全局引擎载荷的替代实体。\n",
        locale=loc,
    )
    return "\n\n" + boundary.rstrip() + "\n"


def _qoder_user_agent_content_main(source: Path, *, locale: str | None = None) -> str:
    """用户级主审计智能体入口：宿主模板渲染 + 用户级边界段。"""
    loc = _resolve_locale_name(locale)
    entry = render_qoder_agent_entry(source, locale=loc)
    return entry.rstrip("\n") + _qoder_user_agent_boundary(locale=loc)


def _qoder_user_agent_content_worker(*, locale: str | None = None) -> str:
    """用户级并发 worker 子智能体入口：宿主模板渲染 + 用户级边界段。"""
    loc = _resolve_locale_name(locale)
    entry = render_qoder_worker_entry(locale=loc)
    return entry.rstrip("\n") + _qoder_user_agent_boundary(locale=loc)


def _qoder_skill_source(root: Path, source: Path) -> Path | None:
    for cand in (
        root / "ecosystem" / "plugins" / "bugx" / "skills" / "bugx" / "SKILL.md",
        root / "plugins" / "bugx" / "skills" / "bugx" / "SKILL.md",
        source / "plugins" / "bugx" / "skills" / "bugx" / "SKILL.md",
    ):
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _qoder_avatar_source(root: Path, source: Path) -> Path | None:
    for cand in (
        root / "core" / "assets" / "bugx-avatar-512.png",
        root / "ecosystem" / "plugins" / "bugx" / "assets" / "bugx-avatar-512.png",
        source / "assets" / "bugx-avatar-512.png",
        source / "plugins" / "bugx" / "assets" / "bugx-avatar-512.png",
    ):
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def _qoder_plugin_manifest(
    *, has_logo: bool, has_skills: bool,
) -> dict[str, object]:
    manifest: dict[str, object] = {
        "name": "bugx",
        "displayName": "BugX",
        "version": __version__,
        "description": (
            "Autonomous code review and testing agent. Catches hidden deep bugs, "
            "verifies issues with sandboxed PoCs, and guards delivery quality."
        ),
        "descriptionZh": "BugX 自主代码审查与测试智能体：深挖隐藏 Bug、沙箱 PoC 实测验证并守卫代码交付质量。",
        "author": {"name": "BugX", "url": "https://bugx.dev"},
        "homepage": "https://bugx.dev",
        "keywords": ["bugx", "security", "code-review", "testing", "mcp"],
        "category": "developer-tools",
        "tags": ["security", "code-review", "testing"],
        "agents": "./agents/",
    }
    if has_logo:
        manifest["logo"] = "./assets/bugx-avatar-512.png"
    if has_skills:
        manifest["skills"] = "./skills/"
    return manifest


def _install_qoder_user_plugin(
    root: Path, source: Path, *, locale: str | None = None,
) -> dict[str, object]:
    """Install Qoder user-level plugin under ~/.qoder/plugins/cache/bugx-agent/bugx."""
    plugin_dir = _qoder_user_plugin_cache_dir()
    _assert_no_symlink_components(plugin_dir)
    if plugin_dir.is_symlink():
        raise CliError(f"拒绝覆盖符号链接 Qoder 插件目录: {plugin_dir}")

    skill_src = _qoder_skill_source(root, source)
    avatar_src = _qoder_avatar_source(root, source)
    generated: dict[Path, bytes] = {
        plugin_dir / ".qoder-plugin" / "plugin.json": (
            json.dumps(
                _qoder_plugin_manifest(
                    has_logo=avatar_src is not None,
                    has_skills=skill_src is not None,
                ),
                indent=2,
                ensure_ascii=False,
            ) + "\n"
        ).encode("utf-8"),
        plugin_dir / "agents" / "bugx.md": _qoder_user_agent_content_main(
            source, locale=locale,
        ).encode("utf-8"),
        plugin_dir / "agents" / "bugx-worker.md": _qoder_user_agent_content_worker(
            locale=locale,
        ).encode("utf-8"),
    }
    if skill_src is not None:
        generated[plugin_dir / "skills" / "bugx" / "SKILL.md"] = skill_src.read_bytes()
    if avatar_src is not None:
        generated[plugin_dir / "assets" / "bugx-avatar-512.png"] = avatar_src.read_bytes()

    for target, payload in generated.items():
        if target.is_symlink():
            raise CliError(f"拒绝覆盖符号链接 Qoder 插件文件: {target}")
        _atomic_write_global_file(target, payload)

    plugins_dir = _qoder_user_plugins_dir()
    _assert_no_symlink_components(plugins_dir)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    v2_path = plugins_dir / "installed_plugins_v2.json"
    if v2_path.is_symlink():
        raise CliError(f"拒绝覆盖符号链接 Qoder 插件注册表: {v2_path}")
    v2_data: dict[str, object] = {"version": 2, "plugins": {}}
    if v2_path.is_file():
        loaded = json.loads(v2_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise CliError(f"Qoder installed_plugins_v2.json 格式无效: {v2_path}")
        v2_data = loaded
    plugins_map = v2_data.get("plugins")
    if not isinstance(plugins_map, dict):
        plugins_map = {}
    existing_entries = plugins_map.get("bugx@bugx-agent")
    installed_at = now_iso
    if isinstance(existing_entries, list) and existing_entries and isinstance(existing_entries[0], dict):
        installed_at = str(existing_entries[0].get("installedAt") or now_iso)
    plugins_map["bugx@bugx-agent"] = [
        {
            "scope": "user",
            "installPath": str(plugin_dir),
            "version": __version__,
            "installedAt": installed_at,
            "lastUpdated": now_iso,
            "displayName": "BugX",
            "source": "local",
            "enabled": True,
        }
    ]
    v2_data["version"] = 2
    v2_data["plugins"] = plugins_map
    _atomic_write_global_file(
        v2_path,
        (json.dumps(v2_data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )

    settings_path = _qoder_user_settings_path()
    _assert_no_symlink_components(settings_path)
    if settings_path.is_symlink():
        raise CliError(f"拒绝覆盖符号链接 Qoder settings.json: {settings_path}")
    settings_data: dict[str, object] = {}
    if settings_path.is_file():
        loaded_settings = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(loaded_settings, dict):
            raise CliError(f"Qoder settings.json 格式无效: {settings_path}")
        settings_data = loaded_settings
    enabled_plugins = settings_data.get("enabledPlugins")
    if not isinstance(enabled_plugins, dict):
        enabled_plugins = {}
    enabled_plugins["bugx@bugx-agent"] = True
    settings_data["enabledPlugins"] = enabled_plugins
    _atomic_write_global_file(
        settings_path,
        (json.dumps(settings_data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )

    # 5. 从用户级 ~/.qoder/mcp.json 中主动清理历史遗留的 BugX Supervisor 注册条目（保持项目级隔离）
    try:
        user_mcp = _qoder_user_mcp_path()
        if user_mcp.is_file() and not user_mcp.is_symlink():
            mcp_data = json.loads(user_mcp.read_text(encoding="utf-8"))
            if isinstance(mcp_data, dict) and isinstance(mcp_data.get("mcpServers"), dict):
                servers = mcp_data["mcpServers"]
                bugx_keys = [
                    k for k, v in servers.items()
                    if k in {"bugx-supervisor", "bugx-supervisor-worker", "bugx-cloud"}
                    or (isinstance(v, dict) and any("bugx" in str(arg).lower() for arg in v.get("args", [])))
                ]
                if bugx_keys:
                    for k in bugx_keys:
                        del servers[k]
                    _atomic_write_global_file(
                        user_mcp,
                        (json.dumps(mcp_data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                    )
    except (OSError, json.JSONDecodeError):
        pass

    return {
        "plugin_id": "bugx@bugx-agent",
        "install_path": str(plugin_dir),
        "registry_path": str(v2_path),
        "settings_path": str(settings_path),
    }


def _ensure_qoder_user_agents(
    root: Path, source: Path, *, locale: str | None = None,
) -> dict[str, object]:
    """把主/worker 智能体写入 Qoder 用户级目录，并同步安装 Qoder 原生插件。"""
    agents_dir = _qoder_user_agents_dir()
    if agents_dir.is_symlink():
        raise CliError(_i18n_exc("plugin.qoder_symlink_agents_dir", f"拒绝写入符号链接 Qoder 用户级 agents 目录: {agents_dir}", agents_dir=agents_dir))
    agents_dir.mkdir(parents=True, exist_ok=True)

    generated = {
        agents_dir / "bugx.md": _qoder_user_agent_content_main(source, locale=locale),
        agents_dir / "bugx-worker.md": _qoder_user_agent_content_worker(locale=locale),
    }

    written: list[dict[str, object]] = []
    backups: list[Path] = []
    for target, content in generated.items():
        payload = content.encode("utf-8")
        if target.is_symlink():
            raise CliError(_i18n_exc("plugin.qoder_symlink_asset_refused", f"拒绝覆盖符号链接 Qoder 用户级文件: {target}", target=target))
        if target.is_file() and target.read_bytes() == payload:
            written.append({
                "path": str(target), "status": "unchanged",
                "backup": None, "created": False,
            })
            continue
        backup = _backup_host_resource(root, "qoder", target) if target.exists() else None
        if backup is not None:
            backups.append(backup)
        _atomic_write_global_file(target, payload)
        written.append({
            "path": str(target),
            "status": "created" if backup is None else "upgraded",
            "backup": str(backup) if backup is not None else None,
            "created": backup is None,
        })

    plugin_info = _install_qoder_user_plugin(root, source, locale=locale)

    return {
        "dir": str(agents_dir),
        "written": written,
        "backups": backups,
        "plugin": plugin_info,
    }
