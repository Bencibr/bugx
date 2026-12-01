"""Validate CatPawAI user-level Skill, Custom Agent, and global MCP installation."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from core.hosts.catpaw import _mcp_settings_path

from ..host_adapters import _catpaw_state_db_path, _catpaw_user_skill_paths


def _validate_global_mcp(root: Path) -> tuple[bool, str]:
    target = _mcp_settings_path()
    if target.is_symlink():
        return False, f"CatPawAI MCP 配置是符号链接，拒绝信任: {target}"
    if not target.is_file():
        return False, f"缺少 CatPawAI 全局 MCP 配置: {target}"
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return False, f"CatPawAI 全局 MCP 配置无法解析: {target}: {exc}"
    servers = payload.get("mcpServers") if isinstance(payload, dict) else None
    required = ("bugx-supervisor", "bugx-supervisor-worker", "bugx-cloud")
    if not isinstance(servers, dict) or not all(name in servers for name in required):
        missing = [name for name in required if not isinstance(servers, dict) or name not in servers]
        return False, f"CatPawAI 全局 MCP 缺少必需通道: {', '.join(missing)}"

    root_resolved = root.resolve()
    is_home_scope = root_resolved == Path.home().resolve()
    root_text = str(root_resolved)

    for name, expected_role in (
        ("bugx-supervisor", "host"),
        ("bugx-supervisor-worker", "worker"),
    ):
        entry = servers.get(name)
        if not isinstance(entry, dict) or entry.get("type") not in (None, "stdio"):
            return False, f"CatPawAI MCP 条目不是有效的 stdio 配置: {name}"
        args = entry.get("args")
        if not isinstance(args, list) or "--root" not in args or "--role" not in args:
            return False, f"CatPawAI MCP 条目缺少 --root 或 --role: {name}"
        try:
            root_arg = str(args[args.index("--root") + 1])
            role_arg = str(args[args.index("--role") + 1])
        except (ValueError, IndexError):
            return False, f"CatPawAI MCP 条目 --root 或 --role 缺少参数值: {name}"
        if role_arg != expected_role:
            return False, f"CatPawAI MCP 条目角色错误: {name} 期望 --role {expected_role}，实际 {role_arg}"
        root_path = Path(root_arg)
        if not root_path.is_absolute():
            return False, f"CatPawAI 全局 MCP 必须使用绝对 --root: {name} -> {root_arg}"
        if is_home_scope:
            if not root_path.is_dir():
                return False, f"CatPawAI 全局 MCP 指向的项目目录不存在: {name} -> {root_arg}"
        elif str(root_path.resolve(strict=False)) != root_text:
            return False, f"CatPawAI 全局 MCP 根目录未绑定当前项目: {name} -> {root_arg}（期望 {root_text}）"

    cloud_entry = servers.get("bugx-cloud")
    if not isinstance(cloud_entry, dict) or (
        cloud_entry.get("type") != "http" and not cloud_entry.get("command")
    ):
        return False, "CatPawAI 全局 MCP 的 bugx-cloud 条目无效"

    return True, f"CatPawAI 全局 MCP 已就绪: {target}"


def _validate_custom_agents() -> tuple[bool, str]:
    state_db = _catpaw_state_db_path()
    if state_db.is_symlink():
        return False, f"CatPawAI state.vscdb 是符号链接，拒绝信任: {state_db}"
    if not state_db.is_file():
        return True, ""
    try:
        conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key = 'mt-idekit.mt-idekit-code'",
            ).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return False, f"无法读取 CatPawAI state.vscdb: {exc}"
    if not row or not isinstance(row[0], str):
        return False, "CatPawAI state.vscdb 缺少 mt-idekit.mt-idekit-code 配置"
    try:
        ext_state = json.loads(row[0])
    except json.JSONDecodeError as exc:
        return False, f"CatPawAI state.vscdb JSON 损坏: {exc}"
    if not isinstance(ext_state, dict):
        return False, "CatPawAI state.vscdb 扩展状态格式无效"

    config_key = next(
        (k for k in ext_state if k.startswith("mcopilot_agent_context_state__CATPAW_AGENT_CONFIG_")),
        None,
    )
    if config_key is None:
        return False, "CatPawAI state.vscdb 尚未注册 BugX 自定义 Agent"
    raw_cfg = ext_state.get(config_key)
    try:
        cfg = json.loads(raw_cfg) if isinstance(raw_cfg, str) else raw_cfg
    except json.JSONDecodeError as exc:
        return False, f"CatPawAI 自定义 Agent 配置 JSON 损坏: {exc}"
    agent_list = cfg.get("agentModeConfigList") if isinstance(cfg, dict) else None
    if not isinstance(agent_list, list):
        return False, "CatPawAI 自定义 Agent 列表缺失"
    by_id = {
        item.get("id"): item
        for item in agent_list
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    bugx_agent = by_id.get("bugx")
    worker_agent = by_id.get("bugx-worker")
    if not isinstance(bugx_agent, dict) or not isinstance(worker_agent, dict):
        return False, "CatPawAI state.vscdb 缺少 BugX 或 BugX Worker 自定义 Agent"
    bugx_prompt = str(bugx_agent.get("systemPrompt") or "")
    worker_prompt = str(worker_agent.get("systemPrompt") or "")
    if not worker_prompt or worker_prompt == bugx_prompt or "bugx-worker" not in worker_prompt:
        return False, "CatPawAI BugX Worker 自定义 Agent 提示词未正确绑定 worker 协议"
    subagent_keys = [
        k for k in ext_state if k.startswith("mcopilot_agent_context_state__enableSubAgentMode")
    ]
    if subagent_keys and any(ext_state.get(k) is not True for k in subagent_keys):
        return False, "CatPawAI SubAgent 模式未开启（enableSubAgentMode=false）"
    return True, "自定义 Agent（BugX / BugX Worker）与 SubAgent 模式已就绪"


def validate_install(root: Path) -> tuple[bool, str]:
    skill_paths = _catpaw_user_skill_paths()
    for skill in skill_paths:
        if skill.is_symlink():
            return False, f"CatPawAI Skill 文件是符号链接，拒绝信任: {skill}"
        if not skill.is_file():
            return False, f"缺少 CatPawAI 用户级 Skill: {skill}；请运行 bugx install --agent catpaw"
        try:
            head = skill.read_text(encoding="utf-8")[:4]
        except (OSError, UnicodeDecodeError) as exc:
            return False, f"无法读取 CatPawAI Skill: {skill}: {exc}"
        if head != "---\n":
            return False, f"CatPawAI Skill frontmatter 格式无效（必须以 --- 开头）: {skill}；请运行 bugx install --agent catpaw"

    mcp_ok, mcp_detail = _validate_global_mcp(root)
    if not mcp_ok:
        return False, mcp_detail + "；请运行 bugx install --agent catpaw"

    agent_ok, agent_detail = _validate_custom_agents()
    if not agent_ok:
        return False, agent_detail + "；请运行 bugx install --agent catpaw"

    suffix = f"；{agent_detail}" if agent_detail else ""
    return True, f"CatPawAI 用户级 Skill 与全局 MCP 已就绪（{skill_paths[0]}）{suffix}"
