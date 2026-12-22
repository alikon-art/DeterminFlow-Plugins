"""Offline CLI provider inspection and registration contracts."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, fields
from importlib import import_module, util
import json
import os
from pathlib import Path
import shlex
import sys

import pytest

from determinflow_plugin_cli_agents.backend import claude_probe, codex_rpc
from determinflow_plugin_cli_agents.backend.antigravity_probe import inspect_antigravity
from determinflow_plugin_cli_agents.backend.claude_probe import inspect_claude
from determinflow_plugin_cli_agents.backend.codex_probe import inspect_codex
from determinflow_plugin_cli_agents.backend.cursor_probe import inspect_cursor, parse_cursor_models
from determinflow_plugin_cli_agents.backend.grok_probe import inspect_grok, parse_grok_models
from determinflow_plugin_cli_agents.backend.inspection import inspection_command
from src import extension_api
from test_antigravity_adapter import FAKE as FAKE_AGY, PROVIDER as AGY_PROVIDER, SESSION, methods, records, workspace
from test_codex_adapter import cli
from test_cursor_adapter import FAKE_CURSOR, PROVIDER as CURSOR_PROVIDER, cursor_workspace
from test_grok_adapter import FAKE_GROK, PROVIDER_ID as GROK_PROVIDER_ID, grok_workspace, wire

FIXTURES = Path(__file__).with_name("fixtures")


def executable(tmp_path, script):
    path = tmp_path / "cli 'with spaces"
    path.write_text(f'#!/bin/sh\nexec {shlex.join([sys.executable, str(script)])} "$@"\n')
    path.chmod(0o700)
    return str(path)


def assert_logged_out(result, login):
    assert result["status"] == "unauthenticated"
    assert result["models"] is None and result["models_error"] is None
    assert result["login_command"] in result["reason"]
    assert shlex.split(result["login_command"].rsplit(" && ", 1)[-1]) == login


def assert_detection_error(result):
    assert result["status"] == "error" and result["reason"]
    assert result["login_command"] is None
    assert result["models"] is None and result["models_error"] is None


def test_inspection_command_disables_color_in_child_only(tmp_path):
    env = {"FORCE_COLOR": "1", "CLICOLOR_FORCE": "1", "NO_COLOR": "", "DF_TEST_PRESERVED": "yes"}
    original = env.copy()
    result = asyncio.run(inspection_command(
        sys.executable, "-c", "import json, os\nprint(json.dumps(dict(os.environ)))",
        cwd=str(tmp_path), env=env, timeout=5,
    ))
    assert result.returncode == 0
    child_env = json.loads(result.stdout)
    assert "FORCE_COLOR" not in child_env and "CLICOLOR_FORCE" not in child_env
    assert child_env["NO_COLOR"] == "1" and child_env["DF_TEST_PRESERVED"] == "yes"
    assert env == original


@pytest.mark.parametrize("scenario,expected", [
    ("basic", "ready"), ("not-logged-in", "unauthenticated"),
    ("auth-error", "error"), ("malformed-auth", "error"),
])
def test_claude_inspection(tmp_path, monkeypatch, scenario, expected):
    cli_path = executable(tmp_path, Path(__file__).with_name("fake_claude_cli.py"))
    account = tmp_path / "Claude's profiles" / "inspect"
    monkeypatch.setenv("DF_CLAUDE_HOME", str(account.parent))
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", scenario)
    provider = {"cli": "claude", "cli_path": cli_path, "provider_id": account.name}
    result = asyncio.run(inspect_claude(provider, True))
    assert result["version"] == "2.1.286" and result["status"] == expected
    if expected == "unauthenticated":
        assert_logged_out(result, ["env", f"CLAUDE_CONFIG_DIR={account}", cli_path, "auth", "login"])
    elif expected == "error":
        assert_detection_error(result)
        assert "vendor-private-error" not in str(result)
    else:
        assert result["models"] is None and result["models_error"] is None


def test_claude_inspection_login_timeout_is_an_error(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    async def command(cli_path, *args, **_options):
        if args == ("-v",):
            return CompletedProcess([cli_path, *args], 0, "2.1.286 (Claude Code)", "")
        raise TimeoutError

    monkeypatch.setenv("DF_CLAUDE_HOME", str(tmp_path / "profiles"))
    monkeypatch.setattr(claude_probe, "inspection_command", command)
    result = asyncio.run(inspect_claude(
        {"cli": "claude", "cli_path": "/test/fake-claude", "provider_id": "inspect"}, False,
    ))
    assert_detection_error(result)
    assert result["version"] == "2.1.286" and "超时" in result["reason"]


@pytest.mark.parametrize("scenario,expected", [
    ("not-logged-in", "unauthenticated"), ("old", "error"), ("login-error", "error"),
])
def test_codex_inspection_login_and_errors(cli, scenario, expected):
    cli.set_scenario(scenario)
    result = asyncio.run(inspect_codex(cli.provider, True))
    assert result["status"] == expected
    if expected == "unauthenticated":
        account = cli.workspace.parent / ".codex-determinflow" / cli.provider["provider_id"]
        assert_logged_out(result, ["env", f"CODEX_HOME={account}", cli.provider["cli_path"], "login"])
    else:
        assert_detection_error(result)
    assert not cli.requests("model/list")


@pytest.mark.parametrize("scenario,include_models,models", [
    ("basic", True, ["codex-first", "codex-second"]),
    ("basic", False, None),
    ("models-error", True, None),
])
def test_codex_inspection_model_pages(cli, scenario, include_models, models):
    cli.set_scenario(scenario)
    result = asyncio.run(inspect_codex(cli.provider, include_models))
    assert result["status"] == "ready" and result["version"] == "0.172.0"
    assert result["models"] == models
    assert bool(result["models_error"]) == (scenario == "models-error")
    commands = [row for row in cli.transcript() if "argv" in row]
    assert len(commands) == (3 if include_models else 2)
    assert len({row["cwd"] for row in commands}) == 1
    assert not Path(commands[0]["cwd"]).exists()
    if include_models:
        server = commands[-1]
        assert server["argv"][0] == "app-server"
        assert [arg for arg in server["argv"] if arg.startswith("mcp_servers")] == ["mcp_servers={}"]
        assert server["codex_home"] == commands[0]["codex_home"]
    if models is not None:
        assert [request["params"] for request in cli.requests("model/list")] == [{}, {"cursor": "page-2"}]
    assert not cli.requests("thread/start") and not cli.requests("turn/start")


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
def test_codex_inspection_reaps_hung_server(cli, monkeypatch, stop):
    cli.set_scenario("models-hang")

    async def scenario():
        if stop == "timeout":
            monkeypatch.setattr(codex_rpc, "CODEX_CLI_TIMEOUT", 0.5)
            result = await inspect_codex(cli.provider, True)
            assert result["status"] == "ready" and result["models"] is None
            assert "超时" in result["models_error"]
        else:
            task = asyncio.create_task(inspect_codex(cli.provider, True))
            try:
                async with asyncio.timeout(3):
                    while not cli.transcript_path.exists() or not cli.requests("model/list"):
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert cli.requests("model/list")
        server, = [row for row in cli.transcript() if row.get("argv", [])[:1] == ["app-server"]]
        with pytest.raises(ProcessLookupError):
            os.kill(server["pid"], 0)
        assert not Path(server["cwd"]).exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["ready", "ready-colored", "unauthenticated", "error", "models-error"])
def test_grok_inspection_uses_one_models_command(tmp_path, monkeypatch, grok_workspace, mode):
    account, trace = grok_workspace
    cli_path = executable(tmp_path, FAKE_GROK)
    provider = {"cli": "grok", "cli_path": cli_path, "provider_id": GROK_PROVIDER_ID}
    output = (FIXTURES / "grok-models.txt").read_text()
    expected_ids = ["grok-4.7", "grok-4.7-build-fast", "grok-4.6", "grok-4.5"]
    if mode in {"ready", "ready-colored"}:
        output = output.replace("You are not authenticated.", "You are logged in with fixture.")
        if mode == "ready-colored":
            output = "\n".join(f"\x1b[2m{line}\x1b[22m" for line in output.splitlines())
    elif mode == "error":
        monkeypatch.setenv("DF_TEST_GROK_VERSION", "grok 1.0.61")
    elif mode == "models-error":
        output = "You are logged in with fixture."
    monkeypatch.setenv("DF_TEST_GROK_AUTH", output)
    monkeypatch.setenv("DF_TEST_GROK_MODELS_TRACE", "1")
    result = asyncio.run(inspect_grok(provider, True))
    if mode == "error":
        assert_detection_error(result)
        assert "最低支持版本" in result["reason"]
        assert not trace.exists()
        return
    command, = wire(trace)
    assert command["argv"] == ["models"]
    assert not Path(command["cwd"]).exists()
    if mode == "unauthenticated":
        assert parse_grok_models([line.strip() for line in output.splitlines()]) == expected_ids
        assert_logged_out(result, ["env", f"GROK_HOME={account}", cli_path, "login"])
    else:
        assert result["status"] == "ready"
        assert result["models"] == (expected_ids if mode in {"ready", "ready-colored"} else None)
        assert bool(result["models_error"]) == (mode == "models-error")


def test_cursor_parses_colored_model_list():
    colored = (
        "\x1b[2mAvailable models\x1b[22m\n\n"
        "\x1b[36mauto\x1b[39m \x1b[2m- Auto\x1b[22m\x1b[2m (default)\x1b[22m\n"
        "\x1b[36mgpt-5.3-codex\x1b[39m \x1b[2m- Codex 5.3\x1b[22m\n"
        "\x1b[36mcomposer-2.5\x1b[39m \x1b[2m- Composer 2.5\x1b[22m\n"
    )
    plain = "Available models\n\nauto - Auto (default)\ngpt-5.3-codex - Codex 5.3\ncomposer-2.5 - Composer 2.5\n"
    assert parse_cursor_models(colored) == parse_cursor_models(plain) == ["auto", "gpt-5.3-codex", "composer-2.5"]


@pytest.mark.parametrize("mode", ["ready", "unauthenticated", "error", "models-error", "empty"])
def test_cursor_inspection(tmp_path, monkeypatch, cursor_workspace, mode):
    _, account, trace = cursor_workspace
    cli_path = executable(tmp_path, FAKE_CURSOR)
    provider = {**CURSOR_PROVIDER, "cli_path": cli_path}
    if mode == "ready":
        monkeypatch.setenv("DF_TEST_CURSOR_MODELS", str(FIXTURES / "cursor-models.txt"))
    elif mode == "unauthenticated":
        monkeypatch.setenv("DF_TEST_CURSOR_LOGIN", "partially-authenticated")
    elif mode == "error":
        monkeypatch.setenv("DF_TEST_CURSOR_VERSION", "2026.10.15-e3cb207")
    elif mode == "empty":
        empty = tmp_path / "no models.txt"
        empty.write_text("Available models\n")
        monkeypatch.setenv("DF_TEST_CURSOR_MODELS", str(empty))
    result = asyncio.run(inspect_cursor(provider, True))
    if mode == "unauthenticated":
        assert_logged_out(result, [cli_path, "login"])
    elif mode == "error":
        assert_detection_error(result)
        assert "最低支持版本" in result["reason"]
    else:
        assert result["status"] == "ready" and result["version"] == "2026.10.16-e3cb207"
        rows = records(trace)
        assert [row["argv"] for row in rows] == [["--version"], ["status", "--format", "json"], ["models"]]
        assert {row["env"]["HOME"] for row in rows} == {str(account)}
        assert len({row["cwd"] for row in rows}) == 1 and not Path(rows[0]["cwd"]).exists()
        if mode == "ready":
            assert result["models"] == [
                "auto", "gpt-5.3-codex-low", "gpt-5.3-codex-low-fast", "gpt-5.3-codex", "gpt-5.3-codex-fast",
                "gpt-5.3-codex-high", "gpt-5.3-codex-high-fast", "gpt-5.3-codex-xhigh", "gpt-5.3-codex-xhigh-fast",
                "gpt-5.2", "claude-sonnet-5-thinking-xhigh", "gpt-5.6-luna-high", "grok-4.7-low",
                "grok-4.7-low-fast", "grok-4.7-medium", "grok-4.7-medium-fast", "grok-4.7-high",
                "grok-4.7-high-fast", "grok-4.7-xhigh",
            ]
        elif mode == "empty":
            assert result["models"] == [] and result["models_error"] is None
        else:
            assert result["models"] is None and result["models_error"]


@pytest.mark.parametrize("mode", ["unauthenticated", "error", "status-only"])
def test_antigravity_inspection_without_session(tmp_path, monkeypatch, workspace, mode):
    _, account, trace = workspace
    cli_path = executable(tmp_path, FAKE_AGY)
    provider = {**AGY_PROVIDER, "cli_path": cli_path}
    if mode == "unauthenticated":
        monkeypatch.setenv("DF_TEST_AGY_AUTH", "stderr")
    elif mode == "error":
        monkeypatch.setenv("DF_TEST_AGY_HANDSHAKE", '{"agentInfo.version": "1.5.0"}')
    result = asyncio.run(inspect_antigravity(provider, mode != "status-only"))
    if mode == "unauthenticated":
        script = Path(import_module(inspect_antigravity.__module__).__file__).with_name("antigravity_login.py")
        assert_logged_out(result, [sys.executable, str(script), "--cli-path", cli_path, "--account-dir", str(account)])
    elif mode == "error":
        assert_detection_error(result)
        assert "最低支持版本" in result["reason"]
    else:
        assert result["status"] == "ready" and result["models"] is None
    assert methods(trace) == (["initialize"] if mode == "error" else ["initialize", "authenticate"])


@pytest.mark.parametrize("mode", [
    "config", "fallback", "malformed", "close-unsupported", "close-disconnected", "close-timeout",
])
def test_antigravity_models_close_session(monkeypatch, workspace, mode):
    _, _, trace = workspace
    payload = {"models": {"availableModels": [{"modelId": "fallback", "name": "Fallback"}]}}
    if mode == "config":
        payload["configOptions"] = [
            {"id": "mode", "type": "select", "options": [{"value": "agent"}]},
            {"id": "provider-model", "category": "model", "type": "select", "options": [
                {"value": "first", "name": "First"},
                {"group": "vendor", "options": [{"value": "second", "name": "Second"}]},
            ]},
        ]
    elif mode == "malformed":
        payload["configOptions"] = [{"id": "model", "type": "select", "options": [{"name": "Missing ID"}]}]
    elif mode.startswith("close-"):
        monkeypatch.setenv("DF_TEST_AGY_MODE", mode)
    monkeypatch.setenv("DF_TEST_AGY_MODELS", json.dumps(payload))
    result = asyncio.run(asyncio.wait_for(inspect_antigravity(AGY_PROVIDER, True), timeout=5))
    assert result["status"] == "ready" and result["version"] == "1.5.22"
    assert result["reason"] is None
    expected = {"config": ["first", "second"], "malformed": None}.get(mode, ["fallback"])
    assert result["models"] == expected and bool(result["models_error"]) == (expected is None)
    assert methods(trace) == ["initialize", "authenticate", "session/new", "session/close"]
    rows = records(trace)
    launch = rows[0]
    new, close = [row for row in rows if row.get("method") in ("session/new", "session/close")]
    assert new["params"] == {"cwd": launch["cwd"], "mcpServers": []}
    assert close["params"] == {"sessionId": SESSION}
    with pytest.raises(ProcessLookupError):
        os.kill(launch["pid"], 0)
    assert not Path(launch["cwd"]).exists()


@dataclass(frozen=True)
class LegacyDelegatedRuntime:
    create: type
    probe: object
    takeover: object = None


@dataclass(frozen=True)
class LegacyRuntimeDeclaration:
    kind: str
    cli: str
    label: str
    capabilities: frozenset[str]
    usage_accounting: str
    execution: LegacyDelegatedRuntime


@pytest.mark.parametrize("vendor,program,discovery", [
    ("claude", "claude", False), ("codex", "codex", True), ("grok", "grok", True),
    ("cursor", "cursor-agent", True), ("antigravity", "agy", True),
])
def test_runtime_registration_accepts_new_and_legacy_core(monkeypatch, vendor, program, discovery):
    name = f"determinflow_plugin_cli_agents.backend.{vendor}_registration"
    module = import_module(name)
    attribute = f"{vendor.upper()}_RUNTIME"
    runtime = getattr(module, attribute)
    if "executables" in {field.name for field in fields(extension_api.SessionRuntimeDeclaration)}:
        assert runtime.executables == (program,)
        assert runtime.model_discovery is discovery
        assert callable(runtime.execution.inspect)

    monkeypatch.setattr(extension_api, "DelegatedSessionRuntime", LegacyDelegatedRuntime)
    monkeypatch.setattr(extension_api, "SessionRuntimeDeclaration", LegacyRuntimeDeclaration)
    spec = util.spec_from_file_location(name, module.__file__)
    legacy_module = util.module_from_spec(spec)
    spec.loader.exec_module(legacy_module)
    legacy = getattr(legacy_module, attribute)
    assert legacy.kind == runtime.kind
    assert legacy.execution.create is runtime.execution.create
    assert legacy.execution.probe is runtime.execution.probe
    assert bool(legacy.execution.takeover) == (vendor == "claude")
    assert not hasattr(legacy, "bridge_tool_timeout_seconds")


_DECLARED_BRIDGE_TIMEOUT = {"claude": 660, "codex": 660, "cursor": 60}
_TIMEOUT_UNSET = object()


@dataclass(frozen=True)
class TimeoutRuntimeDeclaration:
    kind: str
    cli: str
    label: str
    capabilities: frozenset[str]
    usage_accounting: str
    execution: LegacyDelegatedRuntime
    executables: tuple[str, ...] = ()
    model_discovery: bool = False
    bridge_tool_timeout_seconds: object = _TIMEOUT_UNSET


@pytest.mark.parametrize("vendor,program,discovery", [
    ("claude", "claude", False), ("codex", "codex", True), ("grok", "grok", True),
    ("cursor", "cursor-agent", True), ("antigravity", "agy", True),
])
def test_bridge_tool_timeout_is_declared_only_when_the_field_exists(monkeypatch, vendor, program, discovery):
    monkeypatch.setattr(extension_api, "DelegatedSessionRuntime", LegacyDelegatedRuntime)
    monkeypatch.setattr(extension_api, "SessionRuntimeDeclaration", TimeoutRuntimeDeclaration)
    name = f"determinflow_plugin_cli_agents.backend.{vendor}_registration"
    source = import_module(name).__file__
    spec = util.spec_from_file_location(f"{name}_timeout_field", source)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = getattr(module, f"{vendor.upper()}_RUNTIME")
    assert runtime.executables == (program,)
    assert runtime.model_discovery is discovery
    assert runtime.bridge_tool_timeout_seconds == _DECLARED_BRIDGE_TIMEOUT.get(vendor, _TIMEOUT_UNSET)
