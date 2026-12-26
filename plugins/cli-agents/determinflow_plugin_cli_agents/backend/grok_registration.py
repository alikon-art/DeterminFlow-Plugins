"""Static registration for the Grok Build runtime."""
from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    SUBAGENTS_DISABLE,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    DelegatedSessionRuntime,
    SessionRuntimeDeclaration,
)

from .grok_probe import inspect_grok, probe_grok
from .grok_runtime import GrokCliSessionRuntime
from .process_tree import executable_names
from .registration import supported_fields, tool_images

GROK_RUNTIME = SessionRuntimeDeclaration(
    kind="cli_grok",
    cli="grok",
    label="Grok Build",
    capabilities=frozenset({PROMPT_APPEND, TOOLS_INJECT, SUBAGENTS_DISABLE, TURN_INTERRUPT, SESSION_RESUME}) | tool_images(),
    usage_accounting="subscription",
    execution=DelegatedSessionRuntime(
        create=GrokCliSessionRuntime, probe=probe_grok,
        **supported_fields(DelegatedSessionRuntime, inspect=inspect_grok),
    ),
    **supported_fields(
        SessionRuntimeDeclaration, executables=executable_names("grok"), model_discovery=True,
    ),
)
