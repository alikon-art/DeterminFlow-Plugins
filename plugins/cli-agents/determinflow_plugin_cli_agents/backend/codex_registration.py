"""Codex 会话运行时的静态登记。"""
from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    SUBAGENTS_DISABLE,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    DelegatedSessionRuntime,
    SessionRuntimeDeclaration,
)

from .codex_probe import inspect_codex, probe_codex
from .codex_rpc import BRIDGE_TOOL_TIMEOUT_SECONDS
from .codex_runtime import CodexCliSessionRuntime
from .process_tree import executable_names
from .registration import supported_fields, tool_images

CODEX_RUNTIME = SessionRuntimeDeclaration(
    kind="cli_codex",
    cli="codex",
    label="Codex",
    capabilities=frozenset({PROMPT_APPEND, TOOLS_INJECT, SUBAGENTS_DISABLE, TURN_INTERRUPT, SESSION_RESUME}) | tool_images(),
    usage_accounting="subscription",
    execution=DelegatedSessionRuntime(
        create=CodexCliSessionRuntime, probe=probe_codex,
        **supported_fields(DelegatedSessionRuntime, inspect=inspect_codex),
    ),
    **supported_fields(
        SessionRuntimeDeclaration,
        executables=executable_names("codex"),
        model_discovery=True,
        bridge_tool_timeout_seconds=BRIDGE_TOOL_TIMEOUT_SECONDS,
    ),
)
