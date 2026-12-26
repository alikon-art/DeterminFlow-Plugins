"""带图片的工具结果：会话记录和事件只留文字。fixtures/tool-images 由五家 CLI 的真实输出精简而来。"""
from __future__ import annotations

import asyncio
from importlib import import_module, util
import json
from pathlib import Path
from typing import Any

import pytest

from determinflow_plugin_cli_agents.backend.antigravity_turn import AntigravityTurn
from determinflow_plugin_cli_agents.backend.claude_runtime import tool_result_text
from determinflow_plugin_cli_agents.backend.codex_turn import CodexTurn
from determinflow_plugin_cli_agents.backend.cursor_turn import CursorTurn
from determinflow_plugin_cli_agents.backend.grok_turn import GrokTurn
from src import extension_api
from src.session_runtime.registry import SessionRuntimeRegistry

from fake_runtime_host import FakeHost
from test_claude_adapter import fake_cli, make_runtime  # noqa: F401

FIXTURES = Path(__file__).with_name("fixtures") / "tool-images"
IMAGE = "aW1hZ2U="
MCP_IMAGE = {"type": "image", "data": IMAGE, "mimeType": "image/png"}
REFERENCE = {"ok": True, "status": "done", "data": {
    "text": "Screenshot of the current page.",
    "tool_image_ref": {
        "sha256": "ab" * 32, "content_type": "image/png", "width": 640, "height": 360, "size": 4096,
    },
}}


def _sample(vendor: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (FIXTURES / f"{vendor}.jsonl").read_text(encoding="utf-8").splitlines()]


def _replay(vendor: str, rows: list[dict[str, Any]], root: Path) -> FakeHost:
    host = FakeHost(root / "private")

    async def scenario() -> None:
        if vendor == "codex":
            turn = CodexTurn(host)
            for row in rows:
                await turn.accept(row["method"], row["params"], "determinflow")
        elif vendor == "cursor":
            cursor = CursorTurn(host, "determinflow")
            for row in rows:
                await cursor.accept({"sessionId": "s", "update": row}, "s")
        else:
            acp = {"grok": GrokTurn, "antigravity": AntigravityTurn}[vendor](host)
            for row in rows:
                await acp.accept(row, "determinflow")

    asyncio.run(scenario())
    return host


def _recorded(host: FakeHost, status: str = "completed") -> str:
    """工具结果的文字。同时核对事件与记录一致、状态正确、没有图片数据。"""
    tools = [entry for entry in host.projections if entry["type"] == "tool"]
    ends = [event for event in host.events if event["type"] == "tool_end"]
    assert len(tools) == len(ends) == 1
    assert (tools[0]["name"], tools[0]["tool_status"], ends[0]["status"]) == ("browser_screenshot", status, status)
    assert ends[0]["result"] == tools[0]["content"]
    assert IMAGE not in json.dumps([host.projections, host.events])
    return tools[0]["content"]


@pytest.mark.parametrize("vendor", ["codex", "grok", "antigravity"])
def test_real_image_results_keep_a_parseable_reference(tmp_path, vendor):
    assert json.loads(_recorded(_replay(vendor, _sample(vendor), tmp_path))) == REFERENCE


def test_claude_image_result_keeps_a_parseable_reference(tmp_path, monkeypatch, fake_cli):  # noqa: F811
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DF_CLAUDE_HOME", raising=False)
    fake_cli.set_scenario("tool-image")
    runtime, host, _ = make_runtime(tmp_path, fake_cli)

    async def scenario() -> None:
        try:
            await runtime.run_turn("截图")
        finally:
            await runtime.close()

    asyncio.run(scenario())
    assert json.loads(_recorded(host)) == REFERENCE


def test_cursor_image_result_carries_only_the_success_flag(tmp_path):
    assert _recorded(_replay("cursor", _sample("cursor"), tmp_path)) == '{"success": true}'


def test_image_only_results_become_a_placeholder(tmp_path):
    codex = _sample("codex")
    codex[-1]["params"]["item"]["result"]["content"] = [MCP_IMAGE]
    grok = _sample("grok")
    grok[-1]["rawOutput"]["output"]["OkayOutput"] = "[image content will be provided separately]"
    antigravity = _sample("antigravity")
    antigravity[-1]["rawOutput"] = "[Resource offloaded to file:///home/user/media_0.png]"
    for vendor, rows in {"codex": codex, "grok": grok, "antigravity": antigravity}.items():
        assert _recorded(_replay(vendor, rows, tmp_path / vendor)) == "[图片]"
    source = {"type": "base64", "media_type": "image/png", "data": IMAGE}
    assert tool_result_text([{"type": "image", "source": source}]) == "[图片]"


@pytest.mark.parametrize("vendor", ["grok", "cursor", "antigravity"])
def test_image_blocks_in_acp_results_are_never_recorded(tmp_path, vendor):
    text = {"type": "text", "text": "页面标题"}
    raw = _sample(vendor)
    raw[-1]["rawOutput"] = {"content": [text, MCP_IMAGE], "note": "保留"}
    assert json.loads(_recorded(_replay(vendor, raw, tmp_path / "raw"))) == {"content": [text], "note": "保留"}

    content = _sample(vendor)
    del content[-1]["rawOutput"]
    content[-1]["content"] = [{"type": "content", "content": MCP_IMAGE}]
    assert _recorded(_replay(vendor, content, tmp_path / "content")) == "[图片]"


def test_failed_results_keep_their_record(tmp_path):
    codex = _sample("codex")
    codex[-1]["params"]["item"].update(status="failed", result=None, error={"message": "截图失败"})
    assert _recorded(_replay("codex", codex, tmp_path / "codex"), "failed") == "截图失败"

    raw = {"type": "MCP", "tool_name": "browser_screenshot", "output": {"ErrorOutput": "截图失败"}}
    for vendor in ("grok", "cursor", "antigravity"):
        rows = _sample(vendor)
        rows[-1].update(status="failed", rawOutput=raw)
        assert json.loads(_recorded(_replay(vendor, rows, tmp_path / vendor), "failed")) == raw


@pytest.mark.parametrize("new_core", [True, False], ids=["new-core", "old-core"])
def test_every_runtime_declares_image_support_when_core_knows_it(monkeypatch, new_core):
    known = extension_api.SESSION_RUNTIME_CAPABILITIES - {"tools.images"}
    known |= {"tools.images"} if new_core else set()
    monkeypatch.setattr(extension_api, "SESSION_RUNTIME_CAPABILITIES", known)
    monkeypatch.setattr("src.session_runtime.registry.SESSION_RUNTIME_CAPABILITIES", known)
    declarations = []
    for vendor in ("claude", "codex", "grok", "cursor", "antigravity"):
        name = f"determinflow_plugin_cli_agents.backend.{vendor}_registration"
        spec = util.spec_from_file_location(name, import_module(name).__file__)
        module = util.module_from_spec(spec)
        spec.loader.exec_module(module)
        declarations.append(getattr(module, f"{vendor.upper()}_RUNTIME"))
    registry = SessionRuntimeRegistry()
    registry.register_plugin("cli-agents", declarations)
    for declaration in declarations:
        capabilities = registry.get(declaration.kind).declaration.capabilities
        assert capabilities == declaration.capabilities
        assert ("tools.images" in capabilities) is new_core
