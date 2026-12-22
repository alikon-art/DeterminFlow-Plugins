from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from determinflow_plugin_cli_agents.backend import acp_rpc, antigravity_runtime
from determinflow_plugin_cli_agents.backend.antigravity_launch import account_directory
from determinflow_plugin_cli_agents.backend.antigravity_probe import probe_antigravity
from determinflow_plugin_cli_agents.backend.antigravity_registration import ANTIGRAVITY_RUNTIME
from determinflow_plugin_cli_agents.backend.antigravity_runtime import AntigravityCliSessionRuntime
from fake_runtime_host import FakeHost
from src.extension_api import CliProviderError, CliQuotaExhausted, CliRuntimeError, SessionRuntimeStart

FAKE = Path(__file__).with_name("fake_antigravity_agent.py")
SESSION = "antigravity-session"
TOKEN = Path("antigravity-acp/antigravity-oauth-token")
PROVIDER = {"cli": "antigravity", "cli_path": str(FAKE), "provider_id": "synthetic-account"}
PRIVATE_ENV = {
    "GEMINI_API_KEY": "remove", "GOOGLE_APPLICATION_CREDENTIALS": "remove",
    "AGY_ACP_FORCE_FILE_STORAGE": "remove", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "old",
    "GEMINI_HOME": "old", "BROWSER": "remove", "DISPLAY": "remove", "WAYLAND_DISPLAY": "remove",
    "GCLOUD_PROJECT": "remove", "CLOUDSDK_CORE_PROJECT": "remove", "SSH_CONNECTION": "old",
}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    base = tmp_path / "account parent"
    base.mkdir(mode=0o700)
    account = base / PROVIDER["provider_id"]
    account.mkdir(mode=0o700)
    (account / TOKEN.parent).mkdir()
    (account / TOKEN).touch()
    trace = tmp_path / "wire.jsonl"
    monkeypatch.setenv("DF_ANTIGRAVITY_HOME", str(base))
    monkeypatch.setenv("DF_TEST_AGY_TRACE", str(trace))
    monkeypatch.setenv("DF_TEST_INHERITED", "keep")
    for key, value in PRIVATE_ENV.items():
        monkeypatch.setenv(key, value)
    return project, account, trace


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def methods(path):
    return [item["method"] for item in records(path) if "method" in item]


class ObservedHost(FakeHost):
    def __init__(self, path):
        super().__init__(path)
        self.holding = asyncio.Event()

    async def emit(self, event):
        await super().emit(event)
        if event.get("content") == "holding":
            self.holding.set()


def runtime(project, *, model="carbon", external=None):
    host = ObservedHost(project.parent / "host")
    startup = SessionRuntimeStart(
        session_id="df", session_type="main", parent_id=None, agent_type="builder",
        workspace_path=str(project), task_description="", model_name=model,
        model_params={"reasoning_effort": "max"}, max_turns=None, external_session_id=external,
        provider=PROVIDER,
    )
    return host, AntigravityCliSessionRuntime(host, startup)


# 依次拒绝错误代理名、错误协议版、缺个人认证、版本过旧、版本格式错、缺系统提示追加能力、缺恢复声明及宣称支持恢复。
@pytest.mark.parametrize("changes,reason", [
    ({"agentInfo.name": "Other"}, "可识别"),
    ({"protocolVersion": 2}, "版本 1"),
    ({"authMethods": []}, "oauth-personal"),
    ({"agentInfo.version": "1.5.0"}, "最低支持"),
    ({"agentInfo.version": None}, "格式无效"),
    ({"agentCapabilities._meta.antigravity.systemPrompt.append": None}, "追加能力"),
    ({"agentCapabilities.sessionCapabilities.resume": None}, "恢复能力"),
    ({"agentCapabilities.sessionCapabilities.resume": True}, "恢复能力"),
])
def test_probe_rejects_each_incompatible_handshake(workspace, monkeypatch, changes, reason):
    # Cases distinguish vendor, protocol, methods, version floor/absence/text/syntax and feature shape.
    monkeypatch.setenv("DF_TEST_AGY_HANDSHAKE", json.dumps(changes))
    result = asyncio.run(probe_antigravity(PROVIDER, "carbon"))
    assert not result["ok"] and reason in result["reason"]
    assert methods(workspace[2]) == ["initialize"]


@pytest.mark.parametrize("name,version", [
    ("Antigravity ACP Server", "v1.5.22"),
    ("antigravity-acp", "agy_acp_server_1.5.1-beta"),
])
def test_probe_uses_handshake_then_auth_without_creating_session(workspace, monkeypatch, name, version):
    project, account, trace = workspace
    monkeypatch.setenv("DF_TEST_AGY_HANDSHAKE", json.dumps({"agentInfo.name": name, "agentInfo.version": version}))
    result = asyncio.run(probe_antigravity(PROVIDER, "carbon"))
    assert result["ok"] and result["logged_in"] and result["version"] == version
    launch, hook, initialize, authenticate = records(trace)
    assert launch["cwd"] != str(project) and not Path(launch["cwd"]).exists()
    assert launch["launch"] == [
        "acp", "--gemini-dir", str(account.resolve()), "--app-data-dir", "antigravity-acp", "--disable-telemetry",
    ]
    assert launch["pid"] == launch["pgid"] and hook["has_hook_at_launch"]
    assert initialize["method"] == "initialize" and initialize["params"]["clientInfo"]["version"]
    assert initialize["params"]["clientCapabilities"] == {
        "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
    }
    assert authenticate["method"] == "authenticate" and authenticate["params"] == {"methodId": "oauth-personal"}
    assert launch["env"] == {
        "DF_TEST_INHERITED": "keep", "GEMINI_HOME": str(account.resolve()),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        "PYTHONUNBUFFERED": "1", "SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 0",
    }


# 依次区别 stdout 标记、stderr 标记、认证错误码、不弹浏览器、stderr 后退出、无标记断连和无关内容。
@pytest.mark.parametrize("mode,logged_out", [
    ("stdout", True), ("stderr", True), ("-32000", True), ("no-browser", True),
    ("stderr-exit", True), ("disconnect", False), ("unrelated", False),
])
def test_auth_probe_handles_markers_without_leaking_urls(workspace, monkeypatch, caplog, capfd, mode, logged_out):
    # A stderr line immediately followed by EOF also verifies the two readers' exit ordering.
    monkeypatch.setenv("DF_TEST_AGY_AUTH", mode)

    async def scenario():
        return await asyncio.wait_for(probe_antigravity(PROVIDER, "carbon"), timeout=3)

    result = asyncio.run(scenario())
    assert not result["ok"] and ("尚未登录" in result["reason"]) == logged_out
    output = capfd.readouterr()
    assert "example.invalid" not in result["reason"] + caplog.text + output.out + output.err
    assert methods(workspace[2]) == ["initialize", "authenticate"]


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory"])
def test_token_requires_regular_file_in_probe_and_new_session(workspace, kind):
    project, account, trace = workspace
    token = account / TOKEN
    token.unlink()
    if kind == "symlink":
        target = project / "synthetic-file"
        target.touch()
        token.symlink_to(target)
    elif kind == "directory":
        token.mkdir()

    async def scenario():
        result = await probe_antigravity(PROVIDER, "carbon")
        assert not result["ok"] and "隔离可能失效" in result["reason"]
        host, session = runtime(project)
        with pytest.raises(CliRuntimeError, match="隔离可能失效"):
            await session.run_turn("hello")
        assert not host.connected and host.bridge_calls == 0

    asyncio.run(scenario())
    assert methods(trace) == ["initialize", "authenticate"] * 2


def test_new_turn_projects_tool_results_and_enforces_permission_order(workspace):
    project, account, trace = workspace

    async def scenario():
        host, session = runtime(project)
        try:
            assert await session.run_turn("normal") == "done"
            assert host.connected and host.external_session_id == SESSION
        finally:
            await session.close()
        return host

    host = asyncio.run(scenario())
    assert host.connected_history == [True, False]
    assert host.provider_turn_ids == ["vendor-turn"]
    assert host.usage_records == [({"prompt_tokens": 10, "completion_tokens": 3}, None)]
    start = next(event for event in host.events if event["type"] == "tool_start")
    assert start == {"type": "tool_start", "run_id": "df-tool",
                     "name": "create_sub_session", "args": {"task": "inspect"}}
    assert host.events[-2]["result"] == "receipt"
    assert host.projections[-1] == {"type": "assistant", "content": "done"}
    transcript = records(trace)
    new = next(item["params"] for item in transcript if item.get("method") == "session/new")
    assert new["cwd"] == str(project)
    assert new["_meta"]["antigravity"]["systemPrompt"]["append"].startswith("APPEND BLOCK\n")
    assert "create_sub_session" in new["_meta"]["antigravity"]["systemPrompt"]["append"]
    assert new["mcpServers"] == [{
        "name": "determinflow", "command": sys.executable, "args": ["-u", "/fake/bridge_server.py"],
        "env": [{"name": "DETERMINFLOW_SESSION_TOKEN_FILE", "value": str(project.parent / "host/session_token")}],
    }]
    configured = [item["params"] for item in transcript if item.get("method") == "session/set_config_option"]
    assert [(p["configId"], p["value"]) for p in configured] == [("model", "carbon"), ("thought_level", "high")]
    replies = {item["id"]: item["result"] for item in transcript if "result" in item}
    assert replies["native"]["outcome"]["optionId"] == "option-reject_once"
    assert replies["no-reject"]["outcome"] == {"outcome": "cancelled"}
    assert replies["interaction"]["outcome"] == {"outcome": "cancelled"}
    assert replies["elicitation"] == {"action": "decline"}
    assert replies["df-tool"]["outcome"]["optionId"] == "option-allow_once"
    assert replies["mcp-swarm"]["outcome"]["optionId"] == "option-allow_once"


@pytest.mark.parametrize("mode, model, ok, match", [
    ("resume-ok", "carbon", True, None),
    ("resume-no-id", "orchestrator", True, None),
    ("resume-different", "carbon", False, "不同会话 ID"),
    ("resume-error", "carbon", False, "恢复失败"),
    ("resume-timeout", "carbon", False, "恢复失败"),
])
def test_resume_keeps_original_id_and_configures_from_selected_options(workspace, monkeypatch, mode, model, ok, match):
    project, _, trace = workspace
    monkeypatch.setenv("DF_TEST_AGY_MODE", mode)
    if mode == "resume-timeout":
        original = acp_rpc.AcpRpc.request

        async def request(rpc, method, params, *, timeout=15):
            return await original(rpc, method, params, timeout=0.1 if method == "session/resume" else timeout)

        monkeypatch.setattr(acp_rpc.AcpRpc, "request", request)

    async def scenario():
        host, session = runtime(project, model=model, external=SESSION)
        host.external_session_id = SESSION
        try:
            if ok:
                assert await session.run_turn("hello") == ""
            else:
                with pytest.raises(CliRuntimeError, match=match):
                    await session.run_turn("hello")
            assert host.external_session_id == SESSION
        finally:
            await session.close()

    asyncio.run(scenario())
    transcript = records(trace)
    resume = next(i["params"] for i in transcript if i.get("method") == "session/resume")
    assert resume["sessionId"] == SESSION and resume["mcpServers"]
    assert resume["_meta"]["antigravity"]["systemPrompt"]["append"].startswith("APPEND BLOCK")
    assert "session/load" not in methods(trace) and "session/new" not in methods(trace)
    assert ("session/prompt" in methods(trace)) == ok
    configured = [(i["params"]["configId"], i["params"]["value"])
                  for i in transcript if i.get("method") == "session/set_config_option"]
    expected = [("model", model)] if ok else []
    if ok and model != "orchestrator":
        expected.append(("thought_level", "high"))
    assert configured == expected


@pytest.mark.parametrize("content, cls, code", [
    ("refusal", CliQuotaExhausted, "quota_exhausted"),
    ("login-expired", CliProviderError, "authentication_failed"),
])
def test_turn_errors_are_typed_and_sanitized(workspace, content, cls, code):
    async def scenario():
        host, session = runtime(workspace[0])
        with pytest.raises(cls) as caught:
            await session.run_turn(content)
        assert caught.value.code == code and "example.invalid" not in str(caught.value)
        assert not host.connected

    asyncio.run(scenario())


def test_the_name_that_arrives_after_a_turn_is_reported_and_keeps_the_process(workspace):
    project, _, trace = workspace

    async def scenario():
        host, session = runtime(project)
        try:
            await session.run_turn("title-idle")
            async with asyncio.timeout(2):
                while not host.titles:
                    await asyncio.sleep(0.01)
            await session.run_turn("hello")
        finally:
            await session.close()
        assert host.titles == ["Why Binary Search Requires Sorted Arrays"]
        assert host.bridge_calls == 1

    asyncio.run(scenario())
    assert "session/resume" not in methods(trace)


def test_idle_output_is_discarded_and_next_turn_rotates_bridge(workspace):
    project, account, trace = workspace

    async def scenario():
        host, session = runtime(project)
        try:
            assert await session.run_turn("start-idle") == ""
            assert not host.events
            async with asyncio.timeout(2):
                while not any(item.get("id") == "idle" for item in records(trace)):
                    await asyncio.sleep(0.01)
            hook = account / "config/hooks.json"
            expected = hook.read_bytes()
            hook.write_text("{}")
            assert await session.run_turn("hello") == ""
            assert not host.events and host.bridge_calls == 2
            assert hook.read_bytes() == expected
        finally:
            await session.close()

    asyncio.run(scenario())
    transcript = records(trace)
    idle = next(i for i in transcript if i.get("id") == "idle")
    assert idle["result"]["outcome"]["optionId"] == "option-reject_once"
    assert methods(trace).count("session/new") == methods(trace).count("session/resume") == 1
    assert [i["pid"] for i in transcript if "launch" in i][0] != [
        i["pid"] for i in transcript if "launch" in i
    ][1]


@pytest.mark.parametrize("content", ["hold", "hold forever"])
def test_interrupt_recovers_even_when_peer_ignores_cancel(workspace, monkeypatch, content):
    monkeypatch.setattr(antigravity_runtime, "_CANCEL_TIMEOUT", 0.1)

    async def scenario():
        host, session = runtime(workspace[0])
        try:
            async with asyncio.timeout(3):
                turn = asyncio.create_task(session.run_turn(content))
                await host.holding.wait()
                await session.interrupt()
                assert await turn == "holding"
            assert host.connected == (content == "hold")
        finally:
            await session.close()

    asyncio.run(scenario())
    assert methods(workspace[2]).count("session/cancel") == 1


def test_group_shutdown_sends_term_before_kill_after_stdin_closes(workspace, monkeypatch):
    monkeypatch.setenv("DF_TEST_AGY_MODE", "ignore-eof")
    monkeypatch.setattr(acp_rpc, "_SHUTDOWN_TIMEOUT", 0.2)
    signals = []
    real = os.killpg

    def killpg(pid, signum):
        assert {"stdin": "closed"} in records(workspace[2])
        signals.append((pid, signum))
        real(pid, signum)

    monkeypatch.setattr(acp_rpc.os, "killpg", killpg)
    assert asyncio.run(probe_antigravity(PROVIDER, "carbon"))["ok"]
    wire = records(workspace[2])
    pid = wire[0]["pid"]
    assert signals == [(pid, signal.SIGTERM), (pid, signal.SIGKILL)]
    assert {"signal": "SIGTERM"} in wire


def test_unverified_group_signals_only_the_process(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    async def scenario():
        process = Mock(pid=321, stderr=None, stdout=asyncio.StreamReader())
        process.wait = AsyncMock(side_effect=[TimeoutError, TimeoutError, 0])
        monkeypatch.setattr(acp_rpc.os, "getpgid", lambda _pid: 999)
        killpg = Mock()
        monkeypatch.setattr(acp_rpc.os, "killpg", killpg)

        async def ignore(*_):
            pass

        rpc = acp_rpc.AcpRpc(process, lambda: None, ignore, lambda *_: {}, process_group=True)
        await rpc.close()
        killpg.assert_not_called()
        assert [call[0] for call in process.method_calls] == ["stdin.close", "wait", "terminate", "wait", "kill", "wait"]

    asyncio.run(scenario())


def test_hooks_replaced_atomically_and_standalone_script_denies(workspace):
    project, account, trace = workspace
    assert asyncio.run(probe_antigravity(PROVIDER, "carbon"))["ok"]
    hook = account / "config/hooks.json"
    expected = hook.read_bytes()
    hook.write_text("{}")
    old = hook.open("rb")
    try:
        assert asyncio.run(probe_antigravity(PROVIDER, "carbon"))["ok"]
        assert old.read() == b"{}" and hook.read_bytes() == expected
    finally:
        old.close()
    item = json.loads(expected)["determinflow"]["PreToolUse"][0]
    assert item["matcher"] == "^(?:ask_question|define_subagent|invoke_subagent|swarm|run_workflow)$"
    handler = item["hooks"][0]
    for event in ("PreToolUse", "Stop"):
        output = subprocess.run(shlex.split(handler["command"]), cwd=project, check=True,
                                input=json.dumps({"hookEventName": event}), capture_output=True, text=True)
        result = json.loads(output.stdout)
        if event == "PreToolUse":
            assert result["decision"] == "deny" and "create_sub_session" in result["reason"]
        else:
            assert result == {}
    assert stat.S_IMODE(hook.stat().st_mode) == 0o600
    hook.unlink()
    outside = project / "sentinel"
    outside.write_text("preserved")
    hook.symlink_to(outside)
    before = len(records(trace))
    result = asyncio.run(probe_antigravity(PROVIDER, "carbon"))
    assert not result["ok"] and "符号链接" in result["reason"] and outside.read_text() == "preserved"
    assert len(records(trace)) == before


@pytest.mark.parametrize("case", ["parent-link", "leaf-link", "mode", "owner", "case-alias", "personal"])
def test_account_directory_rejects_unsafe_paths_without_modifying_them(tmp_path, monkeypatch, case):
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    leaf = parent / "account"
    if case == "parent-link":
        alias = tmp_path / "alias"
        alias.symlink_to(parent, target_is_directory=True)
        leaf = alias / "account"
    elif case == "leaf-link":
        leaf.symlink_to(parent, target_is_directory=True)
    elif case == "mode":
        leaf.mkdir(mode=0o755)
    elif case == "owner":
        monkeypatch.setattr(os, "getuid", lambda: parent.stat().st_uid + 1)
    elif case == "case-alias":
        (parent / "Account").mkdir(mode=0o700)
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        leaf = tmp_path / ".gemini" / "account"
    with pytest.raises(ValueError):
        account_directory(leaf, create=True)
    if case == "mode":
        assert stat.S_IMODE(leaf.stat().st_mode) == 0o755


def test_login_command_runs_same_cli_from_isolated_checkout_without_core(workspace, monkeypatch):
    project, account, trace = workspace
    local_package = Path(__file__).resolve().parents[1] / "determinflow_plugin_cli_agents"
    installation = project.parent / "isolated install"
    shutil.copytree(local_package, installation / local_package.name, ignore=shutil.ignore_patterns("__pycache__"))
    from determinflow_plugin_cli_agents.backend import antigravity_probe as probe_module
    monkeypatch.setattr(probe_module, "__file__", str(installation / local_package.name / "backend/antigravity_probe.py"))
    monkeypatch.setenv("DF_TEST_AGY_AUTH", "-32000")
    result = asyncio.run(probe_antigravity(PROVIDER, "carbon"))
    launch = records(trace)[0]
    command = shlex.split(result["reason"].split("`")[1])
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    subprocess.run(command, cwd=project, env=env, check=True)
    login = records(trace)[-1]
    assert login["launch"] == launch["launch"] + ["--login"] and login["env"] == launch["env"]
    assert login["cwd"] == str(project.resolve())
    rejected = subprocess.run(command + ["--extra"], cwd=project, env=env, capture_output=True)
    assert rejected.returncode == 2 and b"unrecognized arguments" in rejected.stderr


def test_core_routes_configured_provider_to_the_matching_account(workspace, monkeypatch):
    from src.core import model_manager
    from src.session_runtime.availability import resolve_cli_target
    from src.session_runtime.registry import SessionRuntimeRegistry

    config = {"provider_type": "cli_agent", "models": ["carbon"], **PROVIDER}
    monkeypatch.setattr(model_manager, "get_model_manager", lambda: SimpleNamespace(
        get_provider=lambda identifier: config if identifier == PROVIDER["provider_id"] else None,
    ))
    registry = SessionRuntimeRegistry(owner_is_running=lambda owner: owner == "cli-agents")
    registry.register_plugin("cli-agents", [ANTIGRAVITY_RUNTIME])
    entry, provider, model = resolve_cli_target(
        f"{PROVIDER['provider_id']}:carbon", "cli_antigravity", registry,
    )
    assert asyncio.run(entry.declaration.execution.probe(provider, model))["ok"]
    assert records(workspace[2])[0]["env"]["GEMINI_HOME"] == str(workspace[1].resolve())
