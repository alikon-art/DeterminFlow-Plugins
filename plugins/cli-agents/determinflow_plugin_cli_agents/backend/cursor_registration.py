"""Static registration for the Cursor Agent runtime."""
from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    DelegatedSessionRuntime,
    SessionRuntimeDeclaration,
)

from .cursor_probe import inspect_cursor, probe_cursor
from .cursor_runtime import CursorCliSessionRuntime
from .process_tree import executable_names
from .registration import supported_fields, tool_images

# cursor-agent 2026.12.04 的 ACP session/new 不接收工具时限。
# MCP SDK 在没有 toolCallRequestOptions 时使用 timeout ?? 60000 毫秒。
BRIDGE_TOOL_TIMEOUT_SECONDS = 60

CURSOR_RUNTIME = SessionRuntimeDeclaration(
    kind="cli_cursor",
    cli="cursor",
    label="Cursor",
    capabilities=frozenset({PROMPT_APPEND, TOOLS_INJECT, TURN_INTERRUPT, SESSION_RESUME}) | tool_images(),
    usage_accounting="subscription",
    execution=DelegatedSessionRuntime(
        create=CursorCliSessionRuntime, probe=probe_cursor,
        **supported_fields(DelegatedSessionRuntime, inspect=inspect_cursor),
    ),
    **supported_fields(
        SessionRuntimeDeclaration,
        executables=executable_names("cursor-agent"),
        model_discovery=True,
        bridge_tool_timeout_seconds=BRIDGE_TOOL_TIMEOUT_SECONDS,
    ),
)
