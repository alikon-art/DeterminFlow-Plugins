"""CLI agents plugin entrypoint."""

from __future__ import annotations

from src.extension_api import ExtensionManifest

from .antigravity_registration import ANTIGRAVITY_RUNTIME
from .claude_registration import CLAUDE_RUNTIME
from .codex_registration import CODEX_RUNTIME
from .cursor_registration import CURSOR_RUNTIME
from .grok_registration import GROK_RUNTIME


class CliAgentsExtension:
    manifest = ExtensionManifest(
        extension_id="cli-agents",
        name="CLI Agents",
        version="0.1.1",
    )

    def register(self, registrar: object) -> None:
        self.manifest = registrar.manifest
        add_runtime = getattr(registrar, "add_session_runtime", None)
        if not callable(add_runtime):
            raise RuntimeError(
                "Core registrar is missing add_session_runtime; "
                "cli-agents requires the session runtime Core contract"
            )
        add_runtime(CLAUDE_RUNTIME)
        add_runtime(CODEX_RUNTIME)
        add_runtime(GROK_RUNTIME)
        add_runtime(CURSOR_RUNTIME)
        add_runtime(ANTIGRAVITY_RUNTIME)

    async def start(self, runtime: object) -> None:
        return None

    async def stop(self) -> None:
        return None


def create_extension() -> CliAgentsExtension:
    return CliAgentsExtension()
