"""Codex app-server 的本机协议与运行时生命周期测试。"""
from __future__ import annotations

import asyncio
import json
import shlex
import sys
import tomllib
from pathlib import Path

import pytest

from determinflow_plugin_cli_agents.backend.codex_probe import probe_codex
from determinflow_plugin_cli_agents.backend.codex_rpc import CodexRpc
from determinflow_plugin_cli_agents.backend.codex_runtime import CodexCliSessionRuntime
from determinflow_plugin_cli_agents.backend.codex_turn import CodexTurn, codex_failure
from fake_codex_app_server import PRIVATE_ERROR, THREAD_ID, TURN_ID
from fake_runtime_host import FakeHost
from src.extension_api import CliProviderError, CliQuotaExhausted, CliRuntimeError, SessionRuntimeStart

PROVIDER_ID = "codex-account"


class FakeCodex:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.scenario_path = root / "scenario"
        self.set_scenario("basic")
        self.transcript_path = root / "transcript"
        monkeypatch.setenv("FAKE_CODEX_SCENARIO", str(self.scenario_path))
        monkeypatch.setenv("FAKE_CODEX_TRANSCRIPT", str(self.transcript_path))

        script = Path(__file__).with_name("fake_codex_app_server.py")
        cli = root / "verified executable"
        command = shlex.join([sys.executable, str(script)])
        cli.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        cli.chmod(0o755)
        self.provider = {"cli": "codex", "cli_path": str(cli), "provider_id": PROVIDER_ID}
        self.host = FakeHost(root / "private")
        self.runtime = CodexCliSessionRuntime(
            self.host,
            SessionRuntimeStart(
                session_id="df-session", session_type="main", parent_id=None, agent_type="main",
                workspace_path=str(self.workspace), task_description="", model_name="codex-model",
                model_params={"reasoning_effort": "max"}, max_turns=None, external_session_id=None,
                provider=self.provider,
            ),
        )

    def set_scenario(self, scenario: str) -> None:
        self.scenario_path.write_text(scenario)

    def transcript(self) -> list[dict]:
        return [json.loads(line) for line in self.transcript_path.read_text().splitlines()]

    def requests(self, method: str) -> list[dict]:
        return [record for record in self.transcript() if record.get("method") == method]


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeCodex:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("DF_CODEX_HOME", raising=False)
    return FakeCodex(tmp_path, monkeypatch)


def test_turn_translates_stream_and_sets_launch_profile(cli: FakeCodex, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not cli.transcript_path.exists() and cli.host.bridge_calls == 0
    config_parent = cli.workspace.parent / "codex profile"
    config_home = config_parent / PROVIDER_ID
    monkeypatch.setenv("DF_CODEX_HOME", str(config_parent))
    monkeypatch.setenv("CODEX_HOME", str(cli.workspace.parent / "personal-codex"))
    bridge_launch = cli.host.bridge_launch
    command = str(cli.workspace / "桥接 工具" / "Python")
    args = ["-u", str(cli.workspace / '桥接 "脚本"\\服务.py')]

    def launch_bridge() -> dict:
        return {**bridge_launch(), "command": command, "args": args}

    monkeypatch.setattr(cli.host, "bridge_launch", launch_bridge)

    async def scenario() -> None:
        try:
            assert await cli.runtime.run_turn("检查工具") == "已完成"
            assert cli.host.connected
        finally:
            await cli.runtime.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))

    launch, = [record for record in cli.transcript() if record.get("cwd") == str(cli.workspace)]
    assert launch["argv"][:5] == ["app-server", "--disable", "multi_agent", "--disable", "multi_agent_v2"]
    assert launch["argv"][5:7] == ["-c", "agents.enabled=false"]
    assert config_home.stat().st_mode & 0o777 == 0o700
    assert {record["codex_home"] for record in cli.transcript() if "argv" in record} == {str(config_home)}
    options = list(zip(launch["argv"][1::2], launch["argv"][2::2], strict=True))
    assert {value for flag, value in options if flag == "--disable"} == {
        "multi_agent", "multi_agent_v2", "memories", "hooks", "apps", "codex_apps_mcp_2026_07_28",
        "remote_plugin", "recommended_plugins", "tool_suggest", "skill_search",
    }
    assert {value for flag, value in options if flag == "--enable"} == {"computer_use", "skip_host_skill_discovery"}
    overrides = tomllib.loads("\n".join(value for flag, value in options if flag == "-c"))
    assert overrides == {
        "agents": {"enabled": False},
        "memories": {"use_memories": False, "generate_memories": False},
        "skills": {"bundled": {"enabled": False}, "include_instructions": False},
        "plugins": {"_default": {"enabled": False}, "computer-use@openai-bundled": {"enabled": True}},
        "web_search": "live",
        "tools": {
            "update_plan": {"enabled": False},
            "experimental_request_user_input": {"enabled": False},
        },
        "mcp_servers": {"determinflow": {
        "command": command, "args": args,
        "env": {"DETERMINFLOW_SESSION_TOKEN_FILE": str(cli.host.launch_dir / "session_token")},
        "tool_timeout_sec": 660,
        }},
    }
    initialize, = cli.requests("initialize")
    assert initialize["params"]["capabilities"] == {"experimentalApi": True}
    assert cli.transcript().index(cli.requests("initialized")[0]) < cli.transcript().index(cli.requests("thread/start")[0])
    assert not cli.requests("thread/resume")
    assert all(record.get("argv") != ["login", "status"] for record in cli.transcript())
    request, = cli.requests("thread/start")
    assert request["params"] == {
        "cwd": str(cli.workspace), "approvalPolicy": "never", "sandbox": "danger-full-access",
        "developerInstructions": "APPEND BLOCK", "model": "codex-model",
        "config": {"skills": {"config": [{"path": "/synthetic/user skill/SKILL.md", "enabled": False}]}},
    }
    request, = cli.requests("turn/start")
    assert request["params"] == {
        "threadId": THREAD_ID, "input": [{"type": "text", "text": "检查工具"}], "effort": "xhigh",
    }
    assert cli.host.external_session_id == THREAD_ID and cli.host.provider_turn_ids == [TURN_ID]
    assert [event["content"] for event in cli.host.events if event["type"] == "token"] == ["处理中", "已完成"]
    assert [event["content"] for event in cli.host.events if event["type"] == "reasoning_token"] == ["详细思考", "思考摘要"]
    assert [event["name"] for event in cli.host.events if event["type"] == "tool_start"] == [
        "list_sessions", "commandExecution",
    ]
    assert [(event["run_id"], event["status"], event["result"]) for event in cli.host.events if event["type"] == "tool_end"] == [
        ("tool", "completed", "3 sessions"), ("command", "failed", "failed"),
    ]
    assert cli.host.projections[0]["reasoning_content"] == "思考摘要"
    assert cli.host.projections[2]["tool_calls"] == [{"id": "tool", "name": "list_sessions", "args": {"limit": 3}}]
    assert cli.host.projections[3] == {
        "type": "tool", "content": "3 sessions", "name": "list_sessions", "tool_call_id": "tool", "tool_status": "completed",
    }
    assert cli.host.projections[-1] == {"type": "assistant", "content": "已完成"}
    assert cli.host.usage_records == [
        ({}, {"status": "allowed", "rate_limit_type": "five_hour", "resets_at": 1796094000}),
        ({"prompt_tokens": 12, "completion_tokens": 6, "cached_tokens": 4, "reasoning_tokens": 2}, None),
        ({}, {"status": "allowed_warning", "rate_limit_type": "five_hour", "resets_at": 1796094000}),
    ]
    assert not cli.host.connected


@pytest.mark.parametrize(("scenario_name", "message"), [
    ("old", "0.171.9.*0.172.0"), ("invalid-handshake", "握手响应"), ("missing-method", "turn/interrupt"),
    ("invalid-skills-list", "无法读取 Codex Skill 列表"),
])
def test_incompatible_cli_never_receives_user_input(cli: FakeCodex, scenario_name: str, message: str) -> None:
    cli.set_scenario(scenario_name)
    with pytest.raises(CliRuntimeError, match=message) as failure:
        asyncio.run(asyncio.wait_for(cli.runtime.run_turn("不可投递"), 5))

    assert failure.value.code == "runtime_unavailable"
    assert not cli.requests("thread/start") and not cli.requests("turn/start")
    assert not cli.host.connected
    if scenario_name == "missing-method":
        assert cli.requests("initialize") and cli.requests("initialized")


def test_newer_codex_with_required_methods_is_accepted(cli: FakeCodex) -> None:
    cli.set_scenario("future")

    async def scenario() -> None:
        try:
            assert await cli.runtime.run_turn("测试新版") == "已完成"
        finally:
            await cli.runtime.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_replies_to_server_requests_without_host_approval(cli: FakeCodex) -> None:
    cli.set_scenario("server-requests")

    async def scenario() -> None:
        try:
            assert await cli.runtime.run_turn("检查请求") == "已完成"
        finally:
            await cli.runtime.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))
    replies = {record["id"]: record for record in cli.transcript() if "id" in record and "method" not in record}
    assert replies["item/commandExecution/requestApproval"]["result"] == {"decision": "accept"}
    assert replies["item/fileChange/requestApproval"]["result"] == {"decision": "accept"}
    assert replies["item/permissions/requestApproval"]["result"] == {
        "permissions": {"network": {"enabled": True}}, "scope": "turn",
    }
    assert replies["item/tool/requestUserInput"]["result"] == {"answers": {}}
    assert replies["mcpServer/elicitation/request"]["result"] == {"action": "decline"}
    assert replies["item/tool/call"]["error"]["code"] == -32601
    assert replies["account/chatgptAuthTokens/refresh"]["error"]["code"] == -32601


def test_interrupt_uses_current_provider_turn_id(cli: FakeCodex, monkeypatch: pytest.MonkeyPatch) -> None:
    cli.set_scenario("interrupt")

    async def scenario() -> None:
        started = asyncio.Event()
        orig_remember = cli.host.remember_provider_turn_id

        async def remember(turn_id: str) -> None:
            await orig_remember(turn_id)
            started.set()

        monkeypatch.setattr(cli.host, "remember_provider_turn_id", remember)
        turn = asyncio.create_task(cli.runtime.run_turn("等待打断"))
        try:
            await started.wait()
            await cli.runtime.interrupt()
            assert await turn == ""
        finally:
            await cli.runtime.close()
            await asyncio.gather(turn, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), 5))
    request, = cli.requests("turn/interrupt")
    assert request["params"] == {"threadId": THREAD_ID, "turnId": TURN_ID}


@pytest.mark.parametrize("exit_scenario", ["exit-idle", "exit-before-response"])
def test_process_exit_revokes_connection_and_next_turn_resumes(
    cli: FakeCodex, monkeypatch: pytest.MonkeyPatch, exit_scenario: str,
) -> None:
    cli.set_scenario(exit_scenario)

    async def scenario() -> None:
        disconnected = asyncio.Event()
        orig_report = cli.host.report_connected

        def report(connected: bool) -> None:
            if cli.host.connected and not connected:
                disconnected.set()
            orig_report(connected)

        monkeypatch.setattr(cli.host, "report_connected", report)
        try:
            if exit_scenario == "exit-idle":
                assert await cli.runtime.run_turn("空闲后退出") == "已完成"
            else:
                with pytest.raises(CliRuntimeError, match="断开"):
                    await cli.runtime.run_turn("开始后退出")
            await disconnected.wait()
            assert cli.host.provider_turn_ids == [TURN_ID]
            assert not cli.host.connected
            cli.set_scenario("basic")
            assert not cli.host.titles
            assert await cli.runtime.run_turn("恢复会话") == "已完成"
            assert cli.host.bridge_calls == 2
            assert cli.host.titles == ["终端里改的名称"]
        finally:
            await cli.runtime.close()

    asyncio.run(asyncio.wait_for(scenario(), 5))
    start, = cli.requests("thread/start")
    resume, = cli.requests("thread/resume")
    assert resume["params"] == {**start["params"], "threadId": THREAD_ID, "excludeTurns": True}


@pytest.mark.parametrize(("scenario_name", "code", "status"), [
    ("quota", "quota_exhausted", 429),
    ("unauthorized", "authentication_failed", 401),
    ("rateLimitExceeded", "rate_limited", 429),
    ("unavailable", "service_unavailable", 502),
])
def test_vendor_errors_have_stable_public_messages(cli: FakeCodex, scenario_name: str, code: str, status: int) -> None:
    cli.set_scenario(scenario_name)
    with pytest.raises(CliProviderError) as failure:
        asyncio.run(asyncio.wait_for(cli.runtime.run_turn("检查错误"), 5))
    assert failure.value.code == code and failure.value.status_code == status
    assert PRIVATE_ERROR not in str(failure.value)
    if scenario_name == "quota":
        assert isinstance(failure.value, CliQuotaExhausted)
        assert failure.value.resets_at == 1796094000
        assert cli.host.usage_records == [
            ({}, {"status": "rejected", "rate_limit_type": "five_hour", "resets_at": 1796094000}),
        ]


def test_concurrent_close_waits_for_same_process_shutdown(cli: FakeCodex, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        await cli.runtime.run_turn("准备关闭")
        entered, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        close = CodexRpc.close
        close_calls = 0

        async def block_shutdown(rpc: CodexRpc) -> None:
            nonlocal close_calls
            close_calls += 1
            entered.set()
            await release.wait()
            await close(rpc)

        async def join_shutdown() -> None:
            joined.set()
            await cli.runtime.close()

        monkeypatch.setattr(CodexRpc, "close", block_shutdown)
        first = asyncio.create_task(cli.runtime.close())
        await entered.wait()
        second = asyncio.create_task(join_shutdown())
        try:
            await joined.wait()
            assert not first.done() and not second.done()
            assert not cli.host.connected
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not second.done()
        finally:
            release.set()
            await second
            await cli.runtime.close()
        assert close_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize(("scenario_name", "reason", "is_ok"), [
    ("old", "最低支持版本", False),
    ("wrong-cli", "无法识别", False),
    ("not-logged-in", "尚未登录", False),
    ("basic", None, True),
])
def test_probe_is_local_and_checks_version_and_login(
    cli: FakeCodex, scenario_name: str, reason: str | None, is_ok: bool,
) -> None:
    cli.set_scenario(scenario_name)
    result = asyncio.run(probe_codex(cli.provider, "codex-model"))
    assert result["ok"] is is_ok and result["logged_in"] is is_ok
    if reason is not None:
        assert reason in result["reason"]
    else:
        assert result["version"] == "0.172.0" and result["usage_accounting"] == "subscription"
    commands = [entry["argv"] for entry in cli.transcript()]
    expected = [["--version"]]
    if scenario_name in ("basic", "not-logged-in"):
        expected.append(["login", "status"])
    config_home = cli.workspace.parent / ".codex-determinflow" / PROVIDER_ID
    assert {entry["codex_home"] for entry in cli.transcript()} == {str(config_home)}
    if scenario_name == "not-logged-in":
        mkdir, login = result["reason"].split("`")[1].split(" && ", 1)
        assert shlex.split(mkdir) == ["mkdir", "-p", "-m", "700", str(config_home.parent), str(config_home)]
        assert shlex.split(login) == ["env", f"CODEX_HOME={config_home}", cli.provider["cli_path"], "login"]
        assert PRIVATE_ERROR not in str(result)
    assert commands == expected


def test_missing_provider_id_blocks_probe_and_start(cli: FakeCodex) -> None:
    cli.provider.pop("provider_id")

    async def scenario() -> None:
        with pytest.raises(CliRuntimeError, match="需要更新 DeterminFlow Core") as probe_error:
            await probe_codex(cli.provider, "codex-model")
        assert probe_error.value.code == "runtime_unavailable"
        try:
            with pytest.raises(CliRuntimeError, match="需要更新 DeterminFlow Core") as launch_error:
                await cli.runtime.run_turn("blocked")
            assert launch_error.value.code == "runtime_unavailable"
        finally:
            await cli.runtime.close()

    asyncio.run(scenario())
    assert cli.host.bridge_calls == 0 and not cli.transcript_path.exists()
    assert not (cli.workspace.parent / ".codex-determinflow").exists()


def _public_message(error: CliRuntimeError) -> str:
    return str(error)


@pytest.mark.parametrize("error", [
    {"codexErrorInfo": "modelNotFound", "message": PRIVATE_ERROR},
    {"codexErrorInfo": "usageNotIncluded", "message": PRIVATE_ERROR},
    {"codexErrorInfo": {"modelNotFound": {"httpStatusCode": 404}}, "message": PRIVATE_ERROR},
    {"data": {"codexErrorInfo": {"usageNotIncluded": {}}}, "message": PRIVATE_ERROR},
])
def test_codex_failure_maps_unavailable_model(error: dict) -> None:
    failure = codex_failure(error)
    assert isinstance(failure, CliProviderError)
    assert failure.code == "model_unavailable" and failure.status_code == 404
    assert _public_message(failure) == "当前账号不能使用该模型"
    assert PRIVATE_ERROR not in _public_message(failure)


@pytest.mark.parametrize("error", [
    {"codexErrorInfo": "invalidRequest", "message": PRIVATE_ERROR},
    {"codexErrorInfo": "badRequest", "message": PRIVATE_ERROR},
    {"codexErrorInfo": {"badRequest": {}}, "message": PRIVATE_ERROR},
    {"codexErrorInfo": {"invalidRequest": {"httpStatusCode": 400}}, "message": PRIVATE_ERROR},
    {"code": 400, "message": PRIVATE_ERROR},
])
def test_codex_failure_maps_bad_request(error: dict) -> None:
    failure = codex_failure(error)
    assert isinstance(failure, CliProviderError)
    assert failure.code == "bad_request" and failure.status_code == 400
    assert _public_message(failure) == "模型请求被拒绝"
    assert PRIVATE_ERROR not in _public_message(failure)


def test_codex_failure_keeps_existing_mappings() -> None:
    quota = codex_failure(
        {"codexErrorInfo": "usageLimitExceeded", "message": PRIVATE_ERROR},
        {"status": "rejected", "resets_at": 1796094000},
    )
    assert isinstance(quota, CliQuotaExhausted)
    assert quota.code == "quota_exhausted" and quota.status_code == 429 and quota.resets_at == 1796094000
    auth = codex_failure({"codexErrorInfo": "unauthorized", "message": PRIVATE_ERROR})
    assert isinstance(auth, CliProviderError)
    assert auth.code == "authentication_failed" and auth.status_code == 401
    limited = codex_failure({"codexErrorInfo": "rateLimitExceeded", "message": PRIVATE_ERROR})
    assert limited.code == "rate_limited" and limited.status_code == 429
    unavailable = codex_failure({
        "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 502}}, "message": PRIVATE_ERROR,
    })
    assert unavailable.code == "service_unavailable" and unavailable.status_code == 502
    unknown = codex_failure({"codexErrorInfo": "other", "message": PRIVATE_ERROR})
    assert type(unknown) is CliRuntimeError and unknown.code == "session_failed"
    assert _public_message(unknown) == "Codex 本轮执行失败"
    assert PRIVATE_ERROR not in _public_message(unknown)
    assert codex_failure({"codexErrorInfo": "badRequest", "code": 401}).code == "authentication_failed"
    assert codex_failure({"codexErrorInfo": "modelNotFound", "code": 402}).code == "quota_exhausted"


def _retry_events(host: FakeHost) -> list[dict]:
    return [event for event in host.events if event["type"] == "model_retry"]


def test_codex_will_retry_emits_waiting_and_drops_partial_draft(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "private")
    host.supported_events = frozenset({"model_retry"})
    turn = CodexTurn(host)

    async def scenario() -> None:
        await turn.accept(
            "item/agentMessage/delta", {"itemId": "draft", "delta": "半截"}, "determinflow",
        )
        await turn.accept(
            "item/reasoning/textDelta", {"itemId": "thought", "delta": "残稿"}, "determinflow",
        )
        await turn.accept("error", {
            "willRetry": True,
            "error": {
                "message": "Reconnecting... 2/5",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}},
            },
        }, "determinflow")
        assert turn._deltas == {}
        assert _retry_events(host) == [{
            "type": "model_retry", "phase": "waiting", "attempt": 2, "delay_ms": None,
            "retry_at": None, "reason": "stream_interrupted", "budget_remaining_ms": None, "truncate": True,
        }]
        await turn.accept(
            "item/agentMessage/delta", {"itemId": "next", "delta": "续写"}, "determinflow",
        )
        assert _retry_events(host)[1] == {
            "type": "model_retry", "phase": "resumed", "attempt": None, "delay_ms": None,
            "retry_at": None, "reason": None, "budget_remaining_ms": None, "truncate": False,
        }
        assert host.events[-1] == {"type": "token", "content": "续写"}
        text = await turn.finish({
            "status": "completed",
            "items": [{"id": "next", "type": "agentMessage", "text": "续写", "phase": "final_answer"}],
        }, "determinflow")
        assert text == "续写"
        recorded = json.dumps(host.projections, ensure_ascii=False)
        assert "半截" not in recorded and "残稿" not in recorded
        assert "续写" in recorded

    asyncio.run(scenario())


@pytest.mark.parametrize(("error", "attempt", "reason"), [
    ({"message": "Reconnecting... 3/4", "codexErrorInfo": "rateLimitExceeded"}, 3, "rate_limited"),
    ({"message": "Reconnecting... waiting for network", "codexErrorInfo": "serverOverloaded"}, None, "service_unavailable"),
    ({"message": "Reconnecting... 1/4", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 502}}}, 1, "network_unavailable"),
    ({"message": "no fraction", "codexErrorInfo": "other"}, None, None),
    ({"message": "Reconnecting... 1/4", "code": 503}, 1, "service_unavailable"),
])
def test_codex_will_retry_reason_and_attempt(tmp_path: Path, error: dict, attempt: int | None, reason: str | None) -> None:
    host = FakeHost(tmp_path / "private")
    host.supported_events = frozenset({"model_retry"})
    turn = CodexTurn(host)

    async def scenario() -> None:
        await turn.accept("error", {"willRetry": True, "error": error}, "determinflow")

    asyncio.run(scenario())
    assert host.events == [{
        "type": "model_retry", "phase": "waiting", "attempt": attempt, "delay_ms": None,
        "retry_at": None, "reason": reason, "budget_remaining_ms": None, "truncate": False,
    }]


def test_codex_will_retry_accepts_empty_codex_error_info(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "private")
    host.supported_events = frozenset({"model_retry"})
    turn = CodexTurn(host)

    async def scenario() -> None:
        await turn.accept("error", {
            "willRetry": True,
            "error": {"codexErrorInfo": {}},
        }, "determinflow")

    asyncio.run(scenario())
    assert host.events == [{
        "type": "model_retry", "phase": "waiting", "attempt": None, "delay_ms": None,
        "retry_at": None, "reason": None, "budget_remaining_ms": None, "truncate": False,
    }]


def test_codex_item_started_resumes_after_waiting(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "private")
    host.supported_events = frozenset({"model_retry"})
    turn = CodexTurn(host)

    async def scenario() -> None:
        await turn.accept("error", {
            "willRetry": True,
            "error": {"message": "Reconnecting... waiting for network", "codexErrorInfo": "serverOverloaded"},
        }, "determinflow")
        await turn.accept("item/started", {
            "item": {"id": "cmd", "type": "commandExecution", "command": "ls"},
        }, "determinflow")

    asyncio.run(scenario())
    assert host.events[0]["phase"] == "waiting" and host.events[0]["truncate"] is False
    assert host.events[1]["phase"] == "resumed" and host.events[1]["truncate"] is False
    assert host.events[2]["type"] == "tool_start"


def test_codex_will_retry_without_supported_events_stays_silent(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "private")
    assert not hasattr(host, "supported_events")
    turn = CodexTurn(host)

    async def scenario() -> None:
        await turn.accept(
            "item/agentMessage/delta", {"itemId": "draft", "delta": "半截"}, "determinflow",
        )
        await turn.accept("error", {
            "willRetry": True,
            "error": {"message": "Reconnecting... 1/4", "codexErrorInfo": "httpConnectionFailed"},
        }, "determinflow")
        assert turn._deltas == {}
        await turn.accept(
            "item/agentMessage/delta", {"itemId": "next", "delta": "续写"}, "determinflow",
        )
        await turn.finish({"status": "completed", "items": []}, "determinflow")

    asyncio.run(scenario())
    assert not any(event["type"] == "model_retry" for event in host.events)
    recorded = json.dumps(host.projections, ensure_ascii=False)
    assert "半截" not in recorded


def test_codex_terminal_error_still_fails_the_turn(tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "private")
    host.supported_events = frozenset({"model_retry"})
    turn = CodexTurn(host)

    async def scenario() -> None:
        await turn.accept(
            "item/agentMessage/delta", {"itemId": "draft", "delta": "半截"}, "determinflow",
        )
        await turn.accept("error", {
            "willRetry": False,
            "error": {"codexErrorInfo": "modelNotFound", "message": PRIVATE_ERROR},
        }, "determinflow")
        assert "draft" in turn._deltas
        with pytest.raises(CliProviderError) as failure:
            await turn.finish({"status": "failed", "error": {"message": PRIVATE_ERROR}, "items": []}, "determinflow")
        assert failure.value.code == "model_unavailable"
        assert _public_message(failure.value) == "当前账号不能使用该模型"
        assert PRIVATE_ERROR not in _public_message(failure.value)

    asyncio.run(scenario())
    assert not any(event["type"] == "model_retry" for event in host.events)
