"""记录 CLI 适配器经 SessionRuntimeHost 做出的观察。"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any


class FakeHost:
    """只实现 SessionRuntimeHost 契约的测试宿主。"""

    def __init__(self, launch_dir: Path) -> None:
        self.launch_dir = launch_dir
        self.launch_dir.mkdir(parents=True, exist_ok=True)
        self.connected = False
        self.connected_history: list[bool] = []
        self.events: list[dict[str, Any]] = []
        self.projections: list[dict[str, Any]] = []
        self.usage_records: list[tuple[dict[str, int], dict[str, Any] | None]] = []
        self.external_session_id: str | None = None
        self.titles: list[str] = []
        self.provider_turn_ids: list[str] = []
        self.aborted = False
        self.bridge_calls = 0

    def system_prompt(self) -> dict[str, str]:
        return {"mode": "append", "text": "APPEND BLOCK"}

    def bridge_launch(self) -> dict[str, Any]:
        self.bridge_calls += 1
        token_path = self.write_private_file("session_token", f"token-{self.bridge_calls}")
        return {
            "name": "determinflow",
            "command": sys.executable,
            "args": ["-u", "/fake/bridge_server.py"],
            "env": {"DETERMINFLOW_SESSION_TOKEN_FILE": token_path},
        }

    def report_connected(self, connected: bool) -> None:
        self.connected = connected
        self.connected_history.append(connected)

    def write_private_file(self, name: str, content: str) -> str:
        path = self.launch_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o600)
        return str(path)

    async def append_projection(self, message: dict[str, Any]) -> None:
        self.projections.append(dict(message))

    async def remember_provider_turn_id(self, turn_id: str) -> None:
        self.provider_turn_ids.append(turn_id)

    async def emit(self, event: dict[str, Any]) -> None:
        self.events.append(dict(event))

    async def record_usage(self, tokens: dict[str, int], *, quota: dict[str, Any] | None = None) -> None:
        self.usage_records.append((dict(tokens), dict(quota) if quota is not None else None))

    async def remember_external_session_id(self, external_id: str) -> None:
        self.external_session_id = external_id

    async def report_title(self, title: str) -> None:
        self.titles.append(title)

    def abort_requested(self) -> bool:
        return self.aborted
