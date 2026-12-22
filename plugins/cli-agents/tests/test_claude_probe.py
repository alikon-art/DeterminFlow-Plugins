"""Claude Code 本机版本与登录态探测测试。"""
from __future__ import annotations

import asyncio
import json
import shlex
import sys
from pathlib import Path

import pytest

from determinflow_plugin_cli_agents.backend import claude_probe

FAKE_CLI = Path(__file__).with_name("fake_claude_cli.py")
PROVIDER_ID = "claude-account"


@pytest.fixture(autouse=True)
def use_test_config_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DF_CLAUDE_HOME", str(tmp_path / "claude profile"))


def test_probe_claude_reports_version_and_login_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wrapper = tmp_path / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLI}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    transcript = tmp_path / "transcript"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV_FILE", str(transcript))
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "basic")

    provider = {"cli_path": str(wrapper), "provider_id": PROVIDER_ID}
    config_home = tmp_path / "claude profile" / PROVIDER_ID
    result = asyncio.run(claude_probe.probe_claude(provider, "claude-opus-5-5"))
    assert result["ok"] is True
    assert result["provider_type"] == "cli_agent"
    assert result["cli"] == "claude"
    assert result["cli_path"] == str(wrapper)
    assert result["version"] == "2.1.286"
    assert result["logged_in"] is True
    assert result["auth"] == {"logged_in": True, "authMethod": "claude.ai"}
    assert result["model"] == "claude-opus-5-5"
    assert result["usage_accounting"] == "subscription"
    assert "reason" not in result
    status = json.loads(transcript.read_text())
    assert status["argv"] == ["auth", "status", "--json"]
    assert status["env"]["CLAUDE_CONFIG_DIR"] == str(config_home)

    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "not-logged-in")
    result = asyncio.run(claude_probe.probe_claude(provider, "claude-opus-5-5"))
    assert result["ok"] is False and result["logged_in"] is False
    mkdir, login = result["reason"].split("`")[1].split(" && ", 1)
    assert shlex.split(mkdir) == ["mkdir", "-p", "-m", "700", str(config_home.parent), str(config_home)]
    assert shlex.split(login) == ["env", f"CLAUDE_CONFIG_DIR={config_home}", str(wrapper), "auth", "login"]
    assert "vendor-private-error" not in str(result)


@pytest.mark.parametrize("version_text", ["内部诊断文本", "2.1.286 (Other CLI)", "unknown (Claude Code)"])
def test_probe_rejects_unrecognized_claude_version_even_when_logged_in(
    monkeypatch: pytest.MonkeyPatch, version_text: str,
) -> None:
    def fake_run(argv: list[str], _env: dict[str, str]) -> tuple[int, str]:
        if argv[-1] == "-v":
            return 0, version_text
        return 0, '{"loggedIn": true}'

    monkeypatch.setattr(claude_probe, "_run", fake_run)
    provider = {"cli_path": "/local/claude", "provider_id": PROVIDER_ID}
    result = asyncio.run(claude_probe.probe_claude(provider, "fixture"))
    assert result["logged_in"] is True and result["ok"] is False
    assert result["version"] is None and result["reason"]
    assert version_text not in str(result)


def test_cli_auth_status_parses_payload_variants_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        claude_probe,
        "_run",
        lambda _argv, _env: (0, '{"logged_in": true, "subscriptionType": "max"}'),
    )
    assert claude_probe.cli_auth_status("/local/claude", {}) == {
        "logged_in": True,
        "subscriptionType": "max",
    }

    monkeypatch.setattr(claude_probe, "_run", lambda _argv, _env: (0, '{"authMethod": "claude.ai"}'))
    assert claude_probe.cli_auth_status("/local/claude", {}) == {
        "logged_in": True,
        "authMethod": "claude.ai",
    }

    monkeypatch.setattr(claude_probe, "_run", lambda _argv, _env: (1, ""))
    assert claude_probe.cli_auth_status("/local/claude", {}) == {"logged_in": False, "error": "exit 1"}

    monkeypatch.setattr(claude_probe, "_run", lambda _argv, _env: (0, "not-json"))
    assert claude_probe.cli_auth_status("/local/claude", {}) == {"logged_in": False, "error": "unparsable"}

    def raise_oserror(_argv: list[str], _env: dict[str, str]) -> tuple[int, str]:
        raise FileNotFoundError("missing")

    monkeypatch.setattr(claude_probe, "_run", raise_oserror)
    assert claude_probe.cli_auth_status("/local/claude", {}) == {
        "logged_in": False,
        "error": "FileNotFoundError",
    }
