"""Static registration for the Antigravity CLI runtime."""
from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    SUBAGENTS_DISABLE,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    DelegatedSessionRuntime,
    SessionRuntimeDeclaration,
)

from .antigravity_probe import inspect_antigravity, probe_antigravity
from .antigravity_runtime import AntigravityCliSessionRuntime
from .process_tree import executable_names
from .registration import supported_fields, tool_images

ANTIGRAVITY_RUNTIME = SessionRuntimeDeclaration(
    kind="cli_antigravity",
    cli="antigravity",
    label="Antigravity",
    capabilities=frozenset({PROMPT_APPEND, TOOLS_INJECT, SUBAGENTS_DISABLE, TURN_INTERRUPT, SESSION_RESUME}) | tool_images(),
    usage_accounting="subscription",
    execution=DelegatedSessionRuntime(
        create=AntigravityCliSessionRuntime, probe=probe_antigravity,
        **supported_fields(DelegatedSessionRuntime, inspect=inspect_antigravity),
    ),
    **supported_fields(
        SessionRuntimeDeclaration, executables=executable_names("agy"), model_discovery=True,
    ),
)
