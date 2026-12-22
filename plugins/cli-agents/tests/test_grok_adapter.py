from __future__ import annotations

import asyncio
import json
import shlex
import stat
import sys
import tomllib
from pathlib import Path

import pytest

from determinflow_plugin_cli_agents.backend.grok_probe import probe_grok
from determinflow_plugin_cli_agents.backend.grok_runtime import GrokCliSessionRuntime
from fake_runtime_host import FakeHost
from src.extension_api import CliRuntimeError, SessionRuntimeStart

FAKE_GROK = str(Path(__file__).with_name("fake_grok_agent.py"))
MODEL = "grok-4.7-build-fast"
PROVIDER_ID = "grok-account"


class ObservedHost(FakeHost):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.thinking = asyncio.Event()

    async def emit(self, event: dict) -> None:
        await super().emit(event)
        if event["type"] == "reasoning_token":
            self.thinking.set()


@pytest.fixture
def grok_workspace(tmp_path, monkeypatch):
    config_parent = tmp_path / "grok home"
    transcript = tmp_path / "wire.jsonl"
    monkeypatch.setenv("DF_GROK_HOME", str(config_parent))
    monkeypatch.setenv("DF_TEST_GROK_TRANSCRIPT", str(transcript))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "wrong-home"))
    monkeypatch.setenv("GROK_CONFIG", "{}")
    monkeypatch.setenv("XAI_API_KEY", "unused")
    return config_parent / PROVIDER_ID, transcript


def runtime(tmp_path, *, external_session_id=None):
    host = ObservedHost(tmp_path / "launch")
    startup = SessionRuntimeStart(
        session_id="df-session", session_type="main", parent_id=None, agent_type="builder",
        workspace_path=str(tmp_path), task_description="", model_name=MODEL,
        model_params={"reasoning_effort": "max"}, max_turns=None,
        external_session_id=external_session_id, provider={"cli_path": FAKE_GROK, "provider_id": PROVIDER_ID},
    )
    return host, GrokCliSessionRuntime(host, startup)


def wire(transcript: Path):
    return [json.loads(line) for line in transcript.read_text().splitlines()]


def test_grok_turn_config_launch_and_projection(grok_workspace, tmp_path):
    async def scenario():
        home, transcript = grok_workspace
        host, session = runtime(tmp_path)
        home.mkdir(mode=0o700, parents=True)
        config = home / "config.toml"
        config.write_text(
            '# retain this\npaths = {extra_rule_dirs = ["/old"], private = "keep"}\n'
            '[custom]\nvalue = """\n[skills]\n"""\n'
            '[skills]\npaths = [\n  "/custom/skills",\n]\nkeep = "value"\n'
            '[marketplace]\nrequire_sha = true\n[[marketplace.sources]]\nname = "extra"\npath = "/outside"\n'
            '[plugins]\ndisabled = ["already-off"]\n[mcp_servers.project-mcp]\ncommand = "/fake"\n',
        )
        try:
            assert await session.run_turn("normal") == "all done"
            assert host.connected and host.external_session_id == "grok-session"
            assert host.provider_turn_ids == ["turn-normal"]
            assert host.usage_records == [({
                "prompt_tokens": 10, "completion_tokens": 3, "cached_tokens": 2, "reasoning_tokens": 1,
            }, None)]
            assert host.events == [
                {"type": "reasoning_token", "content": "think"},
                {"type": "tool_start", "name": "ask_user", "args": {"question": "test"}, "run_id": "call-1"},
                {"type": "tool_end", "name": "ask_user", "status": "completed", "run_id": "call-1", "result": "answer"},
                {"type": "token", "content": "all "},
                {"type": "token", "content": "done"},
            ]
            assert host.projections == [
                {"type": "assistant", "content": "", "reasoning_content": "think"},
                {"type": "assistant", "content": "", "tool_calls": [
                    {"id": "call-1", "name": "ask_user", "args": {"question": "test"}},
                ]},
                {"type": "tool", "content": "answer", "name": "ask_user", "tool_call_id": "call-1", "tool_status": "completed"},
                {"type": "assistant", "content": "all done"},
            ]
        finally:
            await session.close()
        assert not host.connected

        launch, *messages = wire(transcript)
        assert launch["argv"] == [
            "--no-plan", "--disallowed-tools", "ask_user_question,enter_plan_mode,exit_plan_mode",
            "agent", "--no-leader", "--always-approve", "--model", MODEL, "stdio",
        ]
        assert launch["cwd"] == str(tmp_path)
        env = launch["env"]
        assert env["GROK_HOME"] == str(home.resolve())
        assert env["GROK_MEMORY"] == env["GROK_SUBAGENTS"] == env["GROK_OFFICIAL_MARKETPLACE_AUTO_REGISTER"] == "0"
        assert env["GROK_ASK_USER_QUESTION"] == "0"
        assert env["GROK_SANDBOX"] == "off"
        assert "GROK_CONFIG" not in env and "XAI_API_KEY" not in env
        for vendor in ("CLAUDE", "CURSOR"):
            for surface in ("SKILLS", "RULES", "AGENTS", "MCPS", "HOOKS", "SESSIONS"):
                assert env[f"GROK_{vendor}_{surface}_ENABLED"] == "false"
        by_method = {message.get("method"): message.get("params") for message in messages}
        assert by_method["session/new"] == {
            "cwd": str(tmp_path),
            "mcpServers": [{
                "name": "determinflow", "command": sys.executable,
                "args": ["-u", "/fake/bridge_server.py"],
                "env": [{"name": "DETERMINFLOW_SESSION_TOKEN_FILE", "value": str(host.launch_dir / "session_token")}],
            }],
            "_meta": {"rules": "APPEND BLOCK"},
        }
        assert by_method["session/set_config_option"]["value"] == "high"
        replies = {message["id"]: message["result"] for message in messages if "result" in message}
        assert replies == {
            "permission": {"outcome": {"outcome": "selected", "optionId": "approve"}},
            "question": {"action": "cancel"},
        }
        written = tomllib.loads(config.read_text())
        assert written["custom"]["value"] == "[skills]\n"
        assert written["paths"] == {"extra_rule_dirs": [], "private": "keep"}
        assert written["skills"] == {"paths": [], "ignore": ["/"], "keep": "value"}
        assert written["marketplace"]["sources"] == []
        assert written["marketplace"]["require_sha"] and written["marketplace"]["official_marketplace_auto_installed"]
        assert written["plugins"]["disabled"] == ["already-off", "bundled-extra"]
        assert written["disabled_mcp_servers"] == ["project-mcp"]
        assert written["mcp_servers"]["project-mcp"] == {"command": "/fake"}
        assert "# retain this" in config.read_text()

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_grok_names_that_arrive_after_a_turn_are_reported(grok_workspace, tmp_path):
    async def scenario():
        host, session = runtime(tmp_path)
        try:
            await session.run_turn("normal")
            while len(host.titles) < 2:
                await asyncio.sleep(0.01)
        finally:
            await session.close()
        assert host.titles == ["Session names", "session_summary_generated name"]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_grok_reloads_after_disconnect(grok_workspace, tmp_path):
    async def scenario():
        home, transcript = grok_workspace
        host, session = runtime(tmp_path)
        try:
            with pytest.raises(CliRuntimeError, match="断开"):
                await session.run_turn("crash")
            assert not host.connected and host.provider_turn_ids == ["turn-crash"]
            assert stat.S_IMODE(home.stat().st_mode) == 0o700
            assert await session.run_turn("retry") == "all done"
            assert host.connected and host.bridge_calls == 2
            restored = next(msg["params"] for msg in wire(transcript) if msg.get("method") == "session/load")
            assert restored["sessionId"] == "grok-session"
            assert restored["mcpServers"][0]["name"] == "determinflow"
            assert "history" not in [event.get("content") for event in host.events]
        finally:
            await session.close()

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_grok_cancel_and_concurrent_close(grok_workspace, tmp_path):
    async def scenario():
        _, transcript = grok_workspace
        host, session = runtime(tmp_path, external_session_id="grok-session")
        try:
            async with asyncio.timeout(3):
                turn = asyncio.create_task(session.run_turn("cancel"))
                await host.thinking.wait()
                await asyncio.gather(session.interrupt(), session.interrupt())
                assert await turn == ""
                blocked = asyncio.create_task(session.run_turn("cancel"))
                host.thinking.clear()
                await host.thinking.wait()
                await asyncio.gather(session.close(), session.close())
                with pytest.raises(CliRuntimeError, match="断开"):
                    await blocked
        finally:
            await session.close()
        assert not host.connected
        assert [msg for msg in wire(transcript) if msg.get("method") == "session/cancel"] == [{
            "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "grok-session"},
        }]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_grok_probe_and_pre_prompt_version_guard(grok_workspace, tmp_path, monkeypatch):
    async def scenario():
        home, transcript = grok_workspace
        provider = {"cli_path": FAKE_GROK, "provider_id": PROVIDER_ID}
        assert (await probe_grok(provider, MODEL))["ok"] is True
        monkeypatch.setenv("DF_TEST_GROK_AUTH", "You are not authenticated.\nprivate vendor line")
        no_login = await probe_grok(provider, MODEL)
        assert not no_login["ok"]
        mkdir, login = no_login["reason"].split("`")[1].split(" && ", 1)
        assert shlex.split(mkdir) == ["mkdir", "-p", "-m", "700", str(home.parent), str(home)]
        assert shlex.split(login) == ["env", f"GROK_HOME={home}", FAKE_GROK, "login"]
        assert "private vendor line" not in no_login["reason"]
        monkeypatch.setenv("DF_TEST_GROK_VERSION", "not-grok 1.0.62")
        assert "无法识别" in (await probe_grok(provider, MODEL))["reason"]
        monkeypatch.setenv("DF_TEST_GROK_VERSION", "grok 1.0.61")
        assert "低于最低支持版本" in (await probe_grok(provider, MODEL))["reason"]
        host, session = runtime(tmp_path)
        with pytest.raises(CliRuntimeError, match="最低支持版本") as exc:
            await session.run_turn("never send")
        assert exc.value.code == "runtime_unavailable"
        assert not transcript.exists() and host.bridge_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("setting, reason", [
    ("DF_TEST_GROK_NO_LOAD", "会话恢复能力"),
    ("DF_TEST_GROK_NATIVE_HOOK", "钩子"),
    ("DF_TEST_GROK_MCP_NOT_READY", "未连接 DF 工具桥"),
])
def test_grok_refuses_unavailable_contract(grok_workspace, tmp_path, monkeypatch, setting, reason):
    async def scenario():
        _, transcript = grok_workspace
        monkeypatch.setenv(setting, "1")
        host, session = runtime(tmp_path)
        with pytest.raises(CliRuntimeError, match=reason) as exc:
            await session.run_turn("never send")
        assert exc.value.code == "runtime_unavailable"
        assert not host.connected
        if setting != "DF_TEST_GROK_MCP_NOT_READY":
            assert not host.external_session_id
        assert not transcript.exists() or all(m.get("method") != "session/prompt" for m in wire(transcript))

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))
