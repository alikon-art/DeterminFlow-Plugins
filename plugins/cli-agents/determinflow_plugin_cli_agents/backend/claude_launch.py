"""把会话启动输入和工具桥参数转换为 Claude Code 的 SDK 配置。"""
from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any, Callable

from src.extension_api import CliRuntimeError, SessionRuntimeHost, SessionRuntimeStart

from .cli_home import CliProviderIdError, cli_argv, cli_home_env

CLI_SUBAGENT_TOOLS = ("Agent", "Task")
CLI_QUESTION_AND_PLAN_TOOLS = ("AskUserQuestion", "TodoWrite")
CLI_EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Claude Code 的 mcp.json timeout 单位是毫秒，660 秒写成 660000。
BRIDGE_TOOL_TIMEOUT_SECONDS = 660


def takeover_info(
    cli_path: str, worktree: str, external_id: str | None, provider_id: str | None,
) -> dict[str, Any] | None:
    """终端用同一个外部会话 ID 继续执行。"""
    if not external_id:
        return None
    try:
        home_env = cli_home_env("claude", provider_id)
    except (OSError, RuntimeError, ValueError):
        return None
    argv = cli_argv(cli_path, home_env, f"--resume={external_id}")
    return {"cli": "claude", "argv": argv, "command": shlex.join(argv), "cwd": worktree}


def display_tool_name(cli_tool_name: str, server_name: str) -> str:
    """只从 DF 桥工具名剥掉 Claude 增加的 MCP 前缀。"""
    return cli_tool_name.removeprefix(f"mcp__{server_name}__")


def build_agent_options(
    startup: SessionRuntimeStart,
    host: SessionRuntimeHost,
    bridge: dict[str, Any],
    *,
    append_prompt_path: str,
    stderr: Callable[[str], None],
    resume_session_id: str | None,
    new_session_id: str | None,
) -> Any:
    """只有拉起进程时才导入 Claude SDK 和写 MCP 配置。"""
    try:
        home_env = cli_home_env("claude", startup.provider.get("provider_id"), create=True)
    except CliProviderIdError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise CliRuntimeError("无法准备 Claude Code 专用配置目录", code="runtime_unavailable") from None

    from claude_agent_sdk import ClaudeAgentOptions

    server_name = bridge["name"]
    mcp_config = {
        "mcpServers": {
            server_name: {
                "type": "stdio",
                "command": bridge["command"],
                "args": bridge["args"],
                "env": bridge["env"],
                "timeout": BRIDGE_TOOL_TIMEOUT_SECONDS * 1000,
            },
        },
    }
    mcp_path = host.write_private_file("mcp.json", json.dumps(mcp_config, ensure_ascii=False, indent=2))
    options: dict[str, Any] = {
        "cli_path": startup.provider["cli_path"],
        "cwd": startup.workspace_path,
        "model": startup.model_name or None,
        "system_prompt": None,
        "env": {**home_env, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"},
        "extra_args": {"append-system-prompt-file": append_prompt_path, "no-chrome": None},
        "settings": json.dumps({
            "disableAllHooks": True,
            "disableClaudeAiConnectors": True,
            "syncClaudeAiPlugins": False,
            "syncClaudeAiSkills": False,
        }),
        "setting_sources": ["project"],
        "strict_mcp_config": True,
        "mcp_servers": Path(mcp_path),
        "allowed_tools": [f"mcp__{server_name}"],
        "disallowed_tools": [*CLI_SUBAGENT_TOOLS, "Skill", *CLI_QUESTION_AND_PLAN_TOOLS],
        "permission_mode": "bypassPermissions",
        "include_partial_messages": True,
        "stderr": stderr,
    }
    if isinstance(startup.max_turns, int) and startup.max_turns > 0:
        options["max_turns"] = startup.max_turns
    effort = startup.model_params.get("reasoning_effort")
    if isinstance(effort, str) and effort in CLI_EFFORT_LEVELS:
        options["effort"] = effort
    if resume_session_id:
        options["resume"] = resume_session_id
    elif new_session_id:
        options["session_id"] = new_session_id
    return ClaudeAgentOptions(**options)
