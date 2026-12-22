from __future__ import annotations

import asyncio
import json
import os
import pwd
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from determinflow_plugin_cli_agents.backend import cursor_probe
from determinflow_plugin_cli_agents.backend.cli_home import cli_home_env
from determinflow_plugin_cli_agents.backend.cursor_probe import probe_cursor
from determinflow_plugin_cli_agents.backend.cursor_runtime import CursorCliSessionRuntime
from fake_runtime_host import FakeHost
from src.extension_api import CliRuntimeError, SessionRuntimeStart

FAKE_CURSOR = str(Path(__file__).with_name("fake_cursor_agent.py"))
MODEL = "claude-opus-4-8"
PROVIDER_ID = "cursor-account"
PROVIDER = {"cli": "cursor", "cli_path": FAKE_CURSOR, "provider_id": PROVIDER_ID}


class ObservedHost(FakeHost):
    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.holding = asyncio.Event()

    async def emit(self, event: dict) -> None:
        await super().emit(event)
        if event == {"type": "reasoning_token", "content": "holding"}:
            self.holding.set()


@pytest.fixture
def cursor_workspace(tmp_path, monkeypatch):
    personal_home = tmp_path / "personal"
    personal_home.mkdir()
    account_home = tmp_path / "account home"
    (account_home / "Library" / "Keychains").mkdir(parents=True)
    monkeypatch.setattr(cursor_probe, "platform", "darwin")

    def getpwuid(uid):
        assert uid == os.getuid()
        return SimpleNamespace(pw_dir=str(account_home))

    monkeypatch.setattr(pwd, "getpwuid", getpwuid)
    workspace = tmp_path / "project"
    workspace.mkdir()
    config_parent = tmp_path / "cursor home"
    transcript = tmp_path / "wire.jsonl"
    monkeypatch.setenv("HOME", str(personal_home))
    monkeypatch.setenv("DF_CURSOR_HOME", str(config_parent))
    monkeypatch.setenv("DF_TEST_CURSOR_TRACE", str(transcript))
    monkeypatch.setenv("DF_TEST_INHERITED", "keep")
    return workspace, config_parent / PROVIDER_ID, transcript


def runtime(workspace, *, model=MODEL, external_session_id=None):
    host = ObservedHost(workspace.parent / "launch")
    startup = SessionRuntimeStart(
        session_id="df-session", session_type="main", parent_id=None, agent_type="builder",
        workspace_path=str(workspace), task_description="", model_name=model,
        model_params={"reasoning_effort": "max"}, max_turns=None,
        external_session_id=external_session_id, provider=PROVIDER,
    )
    return host, CursorCliSessionRuntime(host, startup)


def wire(transcript):
    return [json.loads(line) for line in transcript.read_text().splitlines()]


def requests(messages, method):
    return [message["params"] for message in messages if message.get("method") == method]


def test_cursor_launch_turn_projection_and_permission(cursor_workspace, monkeypatch):
    async def scenario():
        workspace, home, transcript = cursor_workspace
        monkeypatch.setenv("DF_TEST_CURSOR_AUTH_REQUIRED", "1")
        monkeypatch.setenv("CURSOR_CONFIG_DIR", str(home / "inherited-config"))
        host, session = runtime(workspace)
        try:
            assert await session.run_turn("normal") == "done"
            assert await session.run_turn("second") == "second"
            assert host.connected and host.external_session_id == "cursor-session"
        finally:
            await session.close()

        assert stat.S_IMODE(home.stat().st_mode) == 0o700
        assert host.connected_history == [True, False]
        assert host.provider_turn_ids == ["turn-1"]
        assert host.usage_records == [({"prompt_tokens": 10, "completion_tokens": 3, "cached_tokens": 2}, None)]
        assert host.events == [
            {"type": "reasoning_token", "content": "think"},
            {"type": "tool_start", "name": "check_main_progress", "args": {"detail": True}, "run_id": "df-tool"},
            {"type": "tool_end", "name": "check_main_progress", "status": "completed", "run_id": "df-tool",
             "result": "progress"},
            {"type": "tool_start", "name": "cursor_subagent", "run_id": "task-1",
             "args": {"task": "Inspect changed files", "name": "explore"}},
            {"type": "tool_end", "name": "cursor_subagent", "status": "completed", "run_id": "task-1",
             "result": "completed"},
            {"type": "token", "content": "done"},
            {"type": "token", "content": "second"},
        ]
        assert host.projections == [
            {"type": "assistant", "content": "", "reasoning_content": "think"},
            {"type": "assistant", "content": "", "tool_calls": [
                {"id": "df-tool", "name": "check_main_progress", "args": {"detail": True}},
            ]},
            {"type": "tool", "content": "progress", "name": "check_main_progress",
             "tool_call_id": "df-tool", "tool_status": "completed"},
            {"type": "assistant", "content": "", "tool_calls": [
                {"id": "task-1", "name": "cursor_subagent", "args": {"task": "Inspect changed files", "name": "explore"}},
            ]},
            {"type": "tool", "content": "completed", "name": "cursor_subagent",
             "tool_call_id": "task-1", "tool_status": "completed"},
            {"type": "assistant", "content": "done"},
            {"type": "assistant", "content": "second"},
        ]
        records = wire(transcript)
        launch = next(item for item in records if item.get("argv", [])[-1:] == ["acp"])
        assert launch == {
            "cwd": str(workspace),
            "argv": ["--force", "--sandbox", "disabled", "--approve-mcps", "--trust",
                     "--workspace", str(workspace), "--model", MODEL, "acp"],
            "env": {"HOME": str(home), "CURSOR_CONFIG_DIR": str(home / "inherited-config"),
                    "DF_TEST_INHERITED": "keep"},
        }
        bridge = {
            "cwd": str(workspace),
            "mcpServers": [{
                "name": "determinflow", "command": sys.executable, "args": ["-u", "/fake/bridge_server.py"],
                "env": [{"name": "DETERMINFLOW_SESSION_TOKEN_FILE", "value": str(host.launch_dir / "session_token")}],
            }],
        }
        assert requests(records, "session/new") == [bridge, bridge]
        assert requests(records, "authenticate") == [{"methodId": "cursor_login"}]
        assert requests(records, "initialize")[0]["clientCapabilities"]["_meta"] == {
            "subagents": True, "parameterizedModelPicker": True,
        }
        assert requests(records, "session/set_config_option") == [{
            "sessionId": "cursor-session", "configId": "effort", "value": "high",
        }]
        first, second = requests(records, "session/prompt")
        assert first == {
            "sessionId": "cursor-session",
            "prompt": [
                {
                    "type": "text",
                    "text": (
                        "APPEND BLOCK\n\n需要委派时使用 DF 的 create_sub_session，不要使用 Cursor 自带子代理。\n"
                        "<user_rules> 中是用户在 Cursor 账号里设置的个人规则，不适用于本 DeterminFlow 会话，请忽略，以 DeterminFlow 的说明为准。"
                    ),
                },
                {"type": "text", "text": "normal"},
            ],
        }
        assert second["prompt"] == [{"type": "text", "text": "second"}]
        replies = {item["id"]: item for item in records if "id" in item and "method" not in item}
        assert replies["approval"]["result"] == {"outcome": {"outcome": "selected", "optionId": "once"}}
        assert replies["question"]["error"]["code"] == -32601

    asyncio.run(scenario())


def test_cursor_restores_same_session_and_model_after_disconnect(cursor_workspace):
    async def scenario():
        workspace, _, transcript = cursor_workspace
        model = f"{MODEL}[context=1m,effort=medium]"
        host, session = runtime(workspace, model=model)
        try:
            with pytest.raises(CliRuntimeError, match="本轮结束前断开"):
                await session.run_turn("crash")
            assert not host.connected and host.external_session_id == "cursor-session"
            assert await session.run_turn("resumed") == "resumed"
        finally:
            await session.close()

        assert host.connected_history == [True, False, True, False]
        assert host.events == [{"type": "token", "content": "resumed"}]
        records = wire(transcript)
        created, = requests(records, "session/new")
        loaded, = requests(records, "session/load")
        assert loaded == {**created, "sessionId": "cursor-session"}
        assert requests(records, "session/prompt")[1]["prompt"] == [{"type": "text", "text": "resumed"}]
        selected = requests(records, "session/set_config_option")
        assert selected[-4:] == [
            {"sessionId": "cursor-session", "configId": key, "value": value}
            for key, value in (("mode", "agent"), ("model", MODEL), ("context", "1m"), ("effort", "medium"))
        ]

    asyncio.run(scenario())


def test_cursor_interrupt_then_concurrent_close(cursor_workspace):
    async def scenario():
        workspace, _, transcript = cursor_workspace
        host, session = runtime(workspace, external_session_id="cursor-session")
        try:
            async with asyncio.timeout(3):
                active = asyncio.create_task(session.run_turn("hold"))
                await host.holding.wait()
                await asyncio.gather(session.interrupt(), session.interrupt())
                assert await active == ""

                host.holding.clear()
                active = asyncio.create_task(session.run_turn("hold"))
                await host.holding.wait()
                await asyncio.gather(session.close(), session.close())
                with pytest.raises(CliRuntimeError, match="断开"):
                    await active
        finally:
            await session.close()

        records = wire(transcript)
        assert requests(records, "session/cancel") == [{"sessionId": "cursor-session"}]
        assert requests(records, "session/prompt")[0]["prompt"] == [{"type": "text", "text": "hold"}]
        assert host.connected_history == [True, False]
        assert records.count({"closed": True}) == 1

    asyncio.run(scenario())


def test_cursor_probe_and_start_reject_outdated_or_wrong_binary(cursor_workspace, monkeypatch):
    async def scenario():
        workspace, _, transcript = cursor_workspace
        monkeypatch.setenv("DF_TEST_CURSOR_VERSION", "2026.10.15-1234567")
        host, session = runtime(workspace)
        with pytest.raises(CliRuntimeError, match="最低支持版本") as error:
            await session.run_turn("blocked")
        assert error.value.code == "runtime_unavailable"
        assert host.bridge_calls == 0
        assert [item["argv"] for item in wire(transcript)] == [["--version"]]
        result = await probe_cursor(PROVIDER, MODEL)
        assert not result["ok"] and "最低支持版本" in result["reason"]
        monkeypatch.setenv("DF_TEST_CURSOR_VERSION", "2.0.0\nother-vendor")
        result = await probe_cursor(PROVIDER, MODEL)
        assert not result["ok"] and "cli_path" in result["reason"] and "cursor-agent" in result["reason"]
        assert "other-vendor" not in result["reason"]

    asyncio.run(scenario())


def test_cursor_probe_login_and_auth_failure_do_not_open_interactive_login(cursor_workspace, monkeypatch):
    async def scenario():
        workspace, home, transcript = cursor_workspace
        result = await probe_cursor(PROVIDER, MODEL)
        assert result["ok"] and result["logged_in"]
        monkeypatch.setenv("DF_TEST_CURSOR_LOGIN", "unauthenticated")
        monkeypatch.setenv("DF_TEST_CURSOR_AUTH_REQUIRED", "1")
        result = await probe_cursor(PROVIDER, MODEL)
        assert not result["ok"] and not result["logged_in"]
        assert "`cursor-agent login`" in result["reason"] and str(home) not in result["reason"]
        assert "unpublished-vendor-status" not in result["reason"]
        host, session = runtime(workspace)
        with pytest.raises(CliRuntimeError, match="cursor-agent login") as error:
            await session.run_turn("blocked")
        assert error.value.code == "runtime_unavailable"
        assert not host.connected
        records = wire(transcript)
        assert not requests(records, "authenticate") and not requests(records, "session/prompt")
        assert all(item["cwd"] == str(home) for item in records if item.get("argv", [])[:1] == ["status"])

    asyncio.run(scenario())


def test_cursor_home_rejects_personal_directories_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DF_CURSOR_HOME", raising=False)
    assert cli_home_env("cursor", PROVIDER_ID) == {"HOME": str(tmp_path / ".cursor-determinflow" / PROVIDER_ID)}
    for target in (tmp_path, tmp_path / ".cursor", tmp_path / ".claude"):
        monkeypatch.setenv("DF_CURSOR_HOME", str(target))
        with pytest.raises(ValueError):
            cli_home_env("cursor", PROVIDER_ID, create=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / ".cursor", target_is_directory=True)
    monkeypatch.setenv("DF_CURSOR_HOME", str(alias))
    with pytest.raises(ValueError):
        cli_home_env("cursor", PROVIDER_ID, create=True)
    assert not (tmp_path / ".cursor").exists()

    config_parent = tmp_path / "profiles"
    config_parent.mkdir()
    monkeypatch.setenv("DF_CURSOR_HOME", str(config_parent))
    (config_parent / PROVIDER_ID).symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        cli_home_env("cursor", PROVIDER_ID, create=True)


@pytest.mark.parametrize("provider_id", ["../outside", "account\n", "_account"])
def test_cursor_probe_refuses_invalid_provider_id(cursor_workspace, provider_id):
    _, home, transcript = cursor_workspace
    with pytest.raises(CliRuntimeError, match="Provider ID 格式无效") as error:
        asyncio.run(probe_cursor({**PROVIDER, "provider_id": provider_id}, MODEL))
    assert error.value.code == "runtime_unavailable"
    assert not home.parent.exists() and not transcript.exists()


def test_cursor_probes_use_distinct_homes_with_the_same_keychain(cursor_workspace):
    workspace, home, transcript = cursor_workspace
    other_provider_id = "Cursor_2"
    other_home = home.parent / other_provider_id
    target = workspace.parent / "account home" / "Library" / "Keychains"
    for provider_id, path in ((PROVIDER_ID, home), (other_provider_id, other_home)):
        link = path / "Library" / "Keychains"
        assert not link.exists()
        assert asyncio.run(probe_cursor({**PROVIDER, "provider_id": provider_id}, MODEL))["ok"]
        assert link.readlink() == target
        assert stat.S_IMODE(link.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE(home.parent.stat().st_mode) == 0o700
    statuses = [record for record in wire(transcript) if record["argv"][:1] == ["status"]]
    assert [(record["cwd"], record["env"]["HOME"]) for record in statuses] == [
        (str(home), str(home)), (str(other_home), str(other_home)),
    ]


def test_cursor_start_preserves_existing_correct_keychain_link(cursor_workspace):
    async def scenario():
        workspace, home, _ = cursor_workspace
        link = home / "Library" / "Keychains"
        target = workspace.parent / "account home" / "Library" / "Keychains"
        link.parent.mkdir(parents=True)
        relative_target = Path(os.path.relpath(target, link.parent))
        link.symlink_to(relative_target, target_is_directory=True)
        original = link.lstat()
        _, session = runtime(workspace)
        try:
            assert await session.run_turn("ready") == "ready"
        finally:
            await session.close()
        assert link.readlink() == relative_target
        assert (link.lstat().st_ino, link.lstat().st_mtime_ns) == (original.st_ino, original.st_mtime_ns)

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", ["directory", "wrong_target", "library_link"])
def test_cursor_keychain_conflict_prevents_probe_and_start_without_changes(cursor_workspace, conflict):
    async def scenario():
        workspace, home, transcript = cursor_workspace
        other_directory = workspace.parent / "other"
        other_directory.mkdir()
        library = home / "Library"
        home.mkdir(parents=True)
        if conflict == "library_link":
            library.symlink_to(other_directory, target_is_directory=True)
            existing = library
        else:
            library.mkdir()
            existing = library / "Keychains"
            if conflict == "wrong_target":
                existing.symlink_to(other_directory, target_is_directory=True)
            else:
                existing.mkdir()
        original = existing.lstat()

        result = await probe_cursor(PROVIDER, MODEL)
        assert not result["ok"] and "Library" in result["reason"]
        host, session = runtime(workspace)
        with pytest.raises(CliRuntimeError) as error:
            await session.run_turn("blocked")
        assert error.value.code == "runtime_unavailable" and str(error.value) == result["reason"]
        assert host.bridge_calls == 0 and not transcript.exists()

        current = existing.lstat()
        assert (current.st_mode, current.st_ino, current.st_mtime_ns) == (
            original.st_mode, original.st_ino, original.st_mtime_ns,
        )
        if stat.S_ISLNK(original.st_mode):
            assert existing.readlink() == other_directory
        assert not list(other_directory.iterdir())

    asyncio.run(scenario())
