"""Claude Code 适配器行为测试：SDK 选项、MCP 配置、事件翻译、额度与错误分类、打断与关停竞态。"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
import sys
from pathlib import Path
from typing import Any

import pytest

from determinflow_plugin_cli_agents.backend.claude_launch import display_tool_name, takeover_info
from determinflow_plugin_cli_agents.backend.claude_registration import CLAUDE_RUNTIME
from determinflow_plugin_cli_agents.backend.claude_runtime import (
    ClaudeCliSessionRuntime,
    classify_cli_failure,
    tool_result_text,
)
from src.extension_api import (
    CliProviderError,
    CliQuotaExhausted,
    CliRuntimeError,
    SessionRuntimeStart,
)

from fake_runtime_host import FakeHost

FAKE_CLI = Path(__file__).with_name("fake_claude_cli.py")
PROVIDER_ID = "claude-account"


@pytest.fixture(autouse=True)
def use_test_config_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DF_CLAUDE_HOME", raising=False)


class FakeCli:
    def __init__(self, root: Path) -> None:
        self.path = root / "claude"
        self.path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLI}" "$@"\n', encoding="utf-8")
        self.path.chmod(0o755)
        self.argv_file = root / "launches.jsonl"
        self.scenario_file = root / "scenario"
        self.scenario_file.write_text("basic", encoding="utf-8")

    def set_scenario(self, name: str) -> None:
        self.scenario_file.write_text(name, encoding="utf-8")

    def launches(self) -> list[dict[str, Any]]:
        if not self.argv_file.exists():
            return []
        return [json.loads(line) for line in self.argv_file.read_text(encoding="utf-8").splitlines() if line]

    def env(self) -> dict[str, str]:
        return {
            "FAKE_CLAUDE_ARGV_FILE": str(self.argv_file),
            "FAKE_CLAUDE_SCENARIO_FILE": str(self.scenario_file),
        }


@pytest.fixture
def fake_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCli:
    monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")
    return FakeCli(tmp_path)


def make_runtime(
    tmp_path: Path,
    fake: FakeCli,
    *,
    session_id: str = "sess-1",
    session_type: str = "main",
    parent_id: str | None = None,
    external_session_id: str | None = None,
    options_seen: list[Any] | None = None,
) -> tuple[ClaudeCliSessionRuntime, FakeHost, SessionRuntimeStart]:
    from claude_agent_sdk import ClaudeSDKClient

    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    host = FakeHost(tmp_path / "cli-sessions" / session_id)
    startup = SessionRuntimeStart(
        session_id=session_id,
        session_type=session_type,
        parent_id=parent_id,
        agent_type="main",
        workspace_path=str(workspace),
        task_description="",
        model_name="claude-fake",
        model_params={"reasoning_effort": "high"},
        max_turns=7,
        external_session_id=external_session_id,
        provider={"cli": "claude", "cli_path": str(fake.path), "provider_id": PROVIDER_ID},
    )

    def make_client(options: Any) -> Any:
        options.env.update(fake.env())
        if options_seen is not None:
            options_seen.append(options)
        return ClaudeSDKClient(options)

    runtime = ClaudeCliSessionRuntime(host, startup, client_factory=make_client)
    return runtime, host, startup


def test_display_tool_name_and_takeover_info(tmp_path: Path) -> None:
    assert display_tool_name("mcp__determinflow__send_message", "determinflow") == "send_message"
    assert display_tool_name("Bash", "determinflow") == "Bash"
    assert takeover_info("/opt/claude", "/ws", None, PROVIDER_ID) is None
    assert takeover_info("/opt/claude", "/ws", "", PROVIDER_ID) is None
    config_home = tmp_path / ".claude-determinflow" / PROVIDER_ID
    args = ["env", f"CLAUDE_CONFIG_DIR={config_home}", "/opt/claude", "--resume=ext-42"]
    expected = {
        "cli": "claude",
        "argv": args,
        "command": shlex.join(args),
        "cwd": "/ws",
    }
    assert takeover_info("/opt/claude", "/ws", "ext-42", PROVIDER_ID) == expected
    assert CLAUDE_RUNTIME.execution is not None
    assert CLAUDE_RUNTIME.execution.takeover(
        "ext-42", "/ws", {"cli": "claude", "cli_path": "/opt/claude", "provider_id": PROVIDER_ID},
    ) == expected
    fallback_args = [*args[:2], "claude", args[-1]]
    assert CLAUDE_RUNTIME.execution.takeover("ext-42", "/ws", {"cli": "claude", "provider_id": PROVIDER_ID}) == {
        "cli": "claude", "argv": fallback_args, "command": shlex.join(fallback_args), "cwd": "/ws",
    }


def test_takeover_info_omits_command_for_rejected_config_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DF_CLAUDE_HOME", str(tmp_path / ".claude"))
    assert takeover_info("/opt/claude", "/ws", "ext-42", PROVIDER_ID) is None


def test_launch_profile_writes_private_files_and_options(tmp_path: Path, fake_cli: FakeCli) -> None:
    options_seen: list[Any] = []
    runtime, host, startup = make_runtime(tmp_path, fake_cli, options_seen=options_seen)
    append_path = host.launch_dir / "append_prompt.md"
    mcp_path = host.launch_dir / "mcp.json"
    assert oct(append_path.stat().st_mode & 0o777) == "0o600"
    assert append_path.read_text(encoding="utf-8") == "APPEND BLOCK"
    assert takeover_info(str(fake_cli.path), startup.workspace_path, host.external_session_id, PROVIDER_ID) is None
    assert not mcp_path.exists()

    async def scenario() -> None:
        try:
            await runtime.run_turn("检查启动配置")
        finally:
            await runtime.close()

    asyncio.run(scenario())
    assert oct(mcp_path.stat().st_mode & 0o777) == "0o600"
    mcp_config = json.loads(mcp_path.read_text(encoding="utf-8"))
    server = mcp_config["mcpServers"]["determinflow"]
    assert server["type"] == "stdio"
    assert server["command"] == sys.executable and server["args"][-1].endswith("bridge_server.py")
    assert server["env"]["DETERMINFLOW_SESSION_TOKEN_FILE"] == str(host.launch_dir / "session_token")
    assert server["timeout"] == 660_000
    assert "token" not in " ".join(server["args"])

    options, = options_seen
    assert options.cli_path == str(fake_cli.path) and options.cwd == startup.workspace_path
    assert options.model == "claude-fake" and options.system_prompt is None
    config_home = tmp_path / ".claude-determinflow" / PROVIDER_ID
    assert config_home.stat().st_mode & 0o777 == 0o700
    assert options.env["CLAUDE_CONFIG_DIR"] == str(config_home)
    assert options.extra_args == {"append-system-prompt-file": str(append_path), "no-chrome": None}
    assert options.setting_sources == ["project"] and options.strict_mcp_config is True
    assert options.mcp_servers == mcp_path
    assert options.disallowed_tools == [
        "Agent", "Task", "Skill", "AskUserQuestion", "TodoWrite",
    ] and options.allowed_tools == ["mcp__determinflow"]
    assert options.permission_mode == "bypassPermissions" and options.include_partial_messages is True
    assert options.can_use_tool is None
    assert "approval.requests" not in CLAUDE_RUNTIME.capabilities
    assert options.max_turns == 7 and options.effort == "high"
    assert options.session_id == host.external_session_id
    takeover = CLAUDE_RUNTIME.execution.takeover(host.external_session_id, startup.workspace_path, startup.provider)
    assert takeover is not None and takeover["command"].endswith(f"--resume={host.external_session_id}")


def test_turn_streams_events_and_projects_record(
    tmp_path: Path, fake_cli: FakeCli, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_parent = tmp_path / "claude profile"
    config_home = config_parent / PROVIDER_ID
    monkeypatch.setenv("DF_CLAUDE_HOME", str(config_parent))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "personal-claude"))
    monkeypatch.setenv("FAKE_CLAUDE_INHERITED", "preserved")
    runtime, host, startup = make_runtime(tmp_path, fake_cli)

    async def scenario() -> str:
        try:
            return await runtime.run_turn("你好，世界")
        finally:
            await runtime.close()

    reply = asyncio.run(scenario())
    assert reply == "完成"
    types = [event["type"] for event in host.events]
    for expected in ("reasoning_token", "token", "tool_call_delta", "tool_start", "tool_end"):
        assert expected in types

    tool_delta = next(event for event in host.events if event["type"] == "tool_call_delta")
    assert tool_delta["id"] == "toolu_send" and tool_delta["name"] == "send_message"
    assert tool_delta["args_delta"] == '{"session_id": "parent", "content": "进度"}'

    tool_start = next(event for event in host.events if event["type"] == "tool_start")
    assert tool_start["name"] == "send_message" and tool_start["run_id"] == "toolu_send"
    assert tool_start["args"] == {"session_id": "parent", "content": "进度"}

    tool_end = next(event for event in host.events if event["type"] == "tool_end")
    assert tool_end["name"] == "send_message" and tool_end["status"] == "completed" and tool_end["run_id"] == "toolu_send"

    assert [entry["type"] for entry in host.projections] == ["assistant", "tool", "assistant"]
    assistant = host.projections[0]
    assert assistant["reasoning_content"] == "先想想"
    assert assistant["content"] == "收到：你好，世界"
    assert assistant["tool_calls"] == [{
        "id": "toolu_send",
        "name": "send_message",
        "args": {"session_id": "parent", "content": "进度"},
    }]
    assert host.projections[1] == {
        "type": "tool",
        "content": '{"success": true}',
        "name": "send_message",
        "tool_call_id": "toolu_send",
        "tool_status": "completed",
    }
    assert host.projections[2]["content"] == "完成"

    assert host.usage_records == [
        ({"prompt_tokens": 220, "completion_tokens": 30, "cached_tokens": 100}, None),
        ({"prompt_tokens": 200, "completion_tokens": 10, "cached_tokens": 0}, None),
    ]
    assert host.external_session_id
    launches = fake_cli.launches()
    assert len(launches) == 1
    argv = launches[0]["argv"]
    assert f"--session-id={host.external_session_id}" in argv
    assert "--strict-mcp-config" in argv and "--setting-sources=project" in argv
    assert argv[argv.index("--disallowedTools") + 1] == "Agent,Task,Skill,AskUserQuestion,TodoWrite"
    assert "--tools" not in argv
    assert "--append-system-prompt-file" in argv
    assert "--no-chrome" in argv
    assert json.loads(argv[argv.index("--settings") + 1]) == {
        "disableAllHooks": True, "disableClaudeAiConnectors": True,
        "syncClaudeAiPlugins": False, "syncClaudeAiSkills": False,
    }
    assert launches[0]["env"] == {
        "CLAUDE_CONFIG_DIR": str(config_home),
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "FAKE_CLAUDE_INHERITED": "preserved",
    }
    assert launches[0]["cwd"] == startup.workspace_path


def test_cold_unload_resumes_with_external_session_id(tmp_path: Path, fake_cli: FakeCli) -> None:
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)

    async def scenario() -> str:
        await runtime.run_turn("第一轮")
        first_id = host.external_session_id
        assert first_id and host.connected
        await runtime.close()
        assert not host.connected
        await runtime.run_turn("第二轮")
        await runtime.close()
        return first_id

    first_id = asyncio.run(scenario())
    launches = fake_cli.launches()
    assert len(launches) == 2
    assert f"--session-id={first_id}" in launches[0]["argv"]
    assert f"--resume={first_id}" in launches[1]["argv"]
    assert host.external_session_id == first_id


async def _until_named(runtime: ClaudeCliSessionRuntime) -> None:
    assert runtime._title_task is not None
    await asyncio.wait_for(runtime._title_task, timeout=5)


def test_a_new_session_asks_claude_code_for_its_name_once(tmp_path: Path, fake_cli: FakeCli) -> None:
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)

    async def scenario() -> None:
        try:
            await runtime.run_turn("第一轮")
            await _until_named(runtime)
            asked = runtime._title_task
            await runtime.run_turn("第二轮")
            assert runtime._title_task is asked
        finally:
            await runtime.close()

    asyncio.run(scenario())
    assert host.titles == ["关于第一轮"]


@pytest.mark.parametrize("old_core", [False, True])
def test_a_missing_name_or_an_older_core_leaves_the_turn_alone(
    tmp_path: Path, fake_cli: FakeCli, old_core: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)
    if old_core:
        monkeypatch.setattr(host, "report_title", None)

    async def scenario() -> str:
        try:
            reply = await runtime.run_turn("有名称" if old_core else "没有名称")
            await _until_named(runtime)
            return reply
        finally:
            await runtime.close()

    assert asyncio.run(scenario()) == "完成"
    assert host.titles == []


def test_unexpected_process_exit_reports_disconnect_while_idle(tmp_path: Path, fake_cli: FakeCli) -> None:
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)

    async def wait_for_disconnect() -> None:
        while host.connected:
            await asyncio.sleep(0.01)

    async def scenario() -> None:
        try:
            assert await runtime.run_turn("完成一轮后保持空闲") == "完成"
            assert host.connected
            os.kill(fake_cli.launches()[0]["pid"], signal.SIGTERM)
            await asyncio.wait_for(wait_for_disconnect(), timeout=2)
            assert not host.connected
            external_id = host.external_session_id
            assert await runtime.run_turn("断开后的第一条消息") == "完成"
            assert host.connected
            launches = fake_cli.launches()
            assert len(launches) == 2 and f"--resume={external_id}" in launches[1]["argv"]
        finally:
            await runtime.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("with_window", [False, True], ids=["status-only", "warning-in-same-window"])
def test_rate_limit_changes_record_quota_with_successful_turn(
    tmp_path: Path, fake_cli: FakeCli, with_window: bool,
) -> None:
    fake_cli.set_scenario("rate_limit_warning" if with_window else "rate_limit_status_only")
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)

    async def scenario() -> None:
        try:
            assert await runtime.run_turn("正常完成") == "完成"
        finally:
            await runtime.close()

    asyncio.run(scenario())
    quota_records = [(tokens, quota) for tokens, quota in host.usage_records if quota is not None]
    token_records = [tokens for tokens, quota in host.usage_records if quota is None]
    assert len(token_records) == 2
    expected_first: dict[str, Any] = {"status": "allowed"}
    if with_window:
        expected_first.update(resets_at=1900000000, rate_limit_type="five_hour")
        assert quota_records == [
            ({}, expected_first),
            ({}, {"status": "allowed_warning", "resets_at": 1900000000, "rate_limit_type": "five_hour"}),
        ]
    else:
        assert quota_records == [({}, expected_first)]


def test_abort_interrupts_cli_turn(tmp_path: Path, fake_cli: FakeCli) -> None:
    fake_cli.set_scenario("interrupt")
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)

    async def scenario() -> str:
        task = asyncio.create_task(runtime.run_turn("慢慢说"))
        for _ in range(200):
            if any(event["type"] == "token" for event in host.events):
                break
            await asyncio.sleep(0.05)
        host.aborted = True
        await runtime.interrupt()
        try:
            return await asyncio.wait_for(task, timeout=15)
        finally:
            await runtime.close()

    reply = asyncio.run(scenario())
    assert reply == "已被打断"
    assert runtime._interrupt_sent is True


def test_process_death_disconnects_and_next_turn_relaunches(tmp_path: Path, fake_cli: FakeCli) -> None:
    fake_cli.set_scenario("crash")
    runtime, host, _startup = make_runtime(tmp_path, fake_cli)

    async def scenario() -> str:
        with pytest.raises(CliRuntimeError):
            await runtime.run_turn("会崩")
        assert not host.connected
        fake_cli.set_scenario("basic")
        try:
            return await runtime.run_turn("重试")
        finally:
            await runtime.close()

    assert asyncio.run(scenario()) == "完成"
    assert len(fake_cli.launches()) == 2


def test_result_errors_surface_as_runtime_failures(tmp_path: Path, fake_cli: FakeCli) -> None:
    async def run_failure(scenario_name: str) -> CliRuntimeError:
        fake_cli.set_scenario(scenario_name)
        runtime, _host, _startup = make_runtime(
            tmp_path, fake_cli, session_id=f"sess-{scenario_name}", session_type="sub", parent_id="parent-1",
        )
        try:
            await runtime.run_turn("做事")
        except CliRuntimeError as exc:
            return exc
        finally:
            await runtime.close()
        raise AssertionError("应当失败")

    quota = asyncio.run(run_failure("ratelimit"))
    assert isinstance(quota, CliQuotaExhausted) and quota.resets_at == 1900000000
    assert quota.code == "quota_exhausted" and quota.status_code == 429

    limit = asyncio.run(run_failure("max_turns"))
    assert limit.code == "execution_limit"

    auth = asyncio.run(run_failure("auth_failed"))
    assert isinstance(auth, CliProviderError)
    assert auth.code == "authentication_failed" and auth.status_code == 401


def test_classify_cli_failure_and_formatting_helpers() -> None:
    assert classify_cli_failure("authentication_failed", None) == ("authentication_failed", 401)
    assert classify_cli_failure("billing_error", None) == ("quota_exhausted", 402)
    assert classify_cli_failure("rate_limit", None) == ("rate_limited", 429)
    assert classify_cli_failure("server_error", 502) == ("service_unavailable", 502)
    assert classify_cli_failure(None, 403) == ("authentication_failed", 403)
    assert classify_cli_failure(None, 429) == ("rate_limited", 429)
    assert classify_cli_failure(None, 503) == ("service_unavailable", 503)
    assert classify_cli_failure(None, 400) == ("bad_request", 400)

    assert tool_result_text(None) == ""
    assert tool_result_text("ok") == "ok"
    assert tool_result_text([{"type": "text", "text": "line1"}, {"type": "json", "v": 1}]) == 'line1\n{"type": "json", "v": 1}'
    assert tool_result_text({"ok": True}) == '{"ok": true}'


def test_classify_cli_failure_maps_model_unavailable_and_bad_request() -> None:
    assert classify_cli_failure(None, 404) == ("model_unavailable", 404)
    assert classify_cli_failure("invalid_request", None) == ("bad_request", 400)
    assert classify_cli_failure("invalid_request", 400) == ("bad_request", 400)
    assert classify_cli_failure("authentication_failed", None) == ("authentication_failed", 401)
    assert classify_cli_failure("billing_error", None) == ("quota_exhausted", 402)
    assert classify_cli_failure("rate_limit", None) == ("rate_limited", 429)
    assert classify_cli_failure("server_error", 502) == ("service_unavailable", 502)
    assert classify_cli_failure("server_error", 404) == ("model_unavailable", 404)
    assert classify_cli_failure(None, 403) == ("authentication_failed", 403)
    assert classify_cli_failure(None, 429) == ("rate_limited", 429)
    assert classify_cli_failure(None, 503) == ("service_unavailable", 503)


def test_classify_cli_failure_404_precedes_assistant_error() -> None:
    assert classify_cli_failure("invalid_request", 404) == ("model_unavailable", 404)


def test_shutdown_close_waits_for_in_flight_disconnect_after_query_failure(tmp_path: Path) -> None:
    """查询失败触发 close() 且断开进行中时发生宿主关停，断开不得被打断，宿主 close() 必须等待完成。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    host = FakeHost(tmp_path / "cli-sessions" / "race")
    startup = SessionRuntimeStart(
        session_id="race",
        session_type="main",
        parent_id=None,
        agent_type="main",
        workspace_path=str(workspace),
        task_description="",
        model_name="claude-fake",
        model_params={},
        max_turns=None,
        external_session_id=None,
        provider={"cli": "claude", "cli_path": "/fake/claude", "provider_id": PROVIDER_ID},
    )

    async def scenario() -> None:
        disconnect_started = asyncio.Event()
        allow_disconnect = asyncio.Event()
        disconnect_finished = asyncio.Event()
        disconnect_calls = 0
        disconnect_cancelled = False

        class FailingQueryClient:
            async def connect(self) -> None:
                return None

            async def query(self, _content: str) -> None:
                raise RuntimeError("query exploded")

            async def disconnect(self) -> None:
                nonlocal disconnect_calls, disconnect_cancelled
                disconnect_calls += 1
                disconnect_started.set()
                try:
                    await allow_disconnect.wait()
                except asyncio.CancelledError:
                    disconnect_cancelled = True
                    raise
                disconnect_finished.set()

        runtime = ClaudeCliSessionRuntime(host, startup, client_factory=lambda _options: FailingQueryClient())
        turn_task = asyncio.create_task(runtime.run_turn("触发查询失败"))
        await asyncio.wait_for(disconnect_started.wait(), timeout=1)

        # 模拟宿主关停：取消进行中的轮次任务，同时/随后调用 runtime.close()。
        turn_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn_task, timeout=1)

        assert disconnect_cancelled is False
        assert disconnect_finished.is_set() is False

        shutdown_close = asyncio.create_task(runtime.close())
        await asyncio.sleep(0)
        assert shutdown_close.done() is False

        allow_disconnect.set()
        await asyncio.wait_for(shutdown_close, timeout=1)
        assert disconnect_finished.is_set() is True
        assert disconnect_calls == 1

        # 完成后重复 close() 幂等返回，不再重复断开。
        await asyncio.wait_for(runtime.close(), timeout=1)
        assert disconnect_calls == 1

    asyncio.run(scenario())
