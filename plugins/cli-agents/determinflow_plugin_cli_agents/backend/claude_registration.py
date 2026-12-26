"""Claude Code 的能力声明、实例工厂和无状态操作。"""
from __future__ import annotations

from typing import Any

from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    SUBAGENTS_DISABLE,
    TERMINAL_TAKEOVER,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    DelegatedSessionRuntime,
    SessionRuntimeDeclaration,
)

from .claude_launch import BRIDGE_TOOL_TIMEOUT_SECONDS, takeover_info
from .claude_probe import inspect_claude, probe_claude
from .claude_runtime import ClaudeCliSessionRuntime
from .process_tree import executable_names
from .registration import supported_fields, tool_images


def _takeover(external_id: str, worktree: str, provider: dict[str, str]) -> dict[str, Any] | None:
    return takeover_info(provider.get("cli_path") or provider["cli"], worktree, external_id, provider.get("provider_id"))


CLAUDE_RUNTIME = SessionRuntimeDeclaration(
    kind="cli_claude",
    cli="claude",
    label="Claude Code",
    capabilities=frozenset({
        PROMPT_APPEND, TOOLS_INJECT, SUBAGENTS_DISABLE, TURN_INTERRUPT,
        SESSION_RESUME, TERMINAL_TAKEOVER,
    }) | tool_images(),
    usage_accounting="subscription",
    execution=DelegatedSessionRuntime(
        create=ClaudeCliSessionRuntime,
        probe=probe_claude,
        takeover=_takeover,
        **supported_fields(DelegatedSessionRuntime, inspect=inspect_claude),
    ),
    **supported_fields(
        SessionRuntimeDeclaration,
        executables=executable_names("claude"),
        model_discovery=False,
        bridge_tool_timeout_seconds=BRIDGE_TOOL_TIMEOUT_SECONDS,
    ),
)
