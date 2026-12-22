"""Grok Build 本机身份、版本与订阅登录探测。"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .cli_home import CliProviderIdError, cli_home_env, cli_login_command, run_hint
from .inspection import inspection_command, inspection_result, strip_ansi_csi
from .process_tree import cleanup_options, run_process

GROK_CLI_TIMEOUT = 15
_MIN_VERSION = (1, 0, 62)
_VERSION = re.compile(r"grok (\d+)\.(\d+)\.(\d+)(?: \([0-9a-f]+\))?")


def grok_env(provider_id: str | None) -> dict[str, str]:
    # 仅使用 DF 专用目录的登录与配置，避免继承个人 Grok 进程的配置和 API 凭据。
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("GROK_", "XAI_"))
    }
    return {
        **env,
        **cli_home_env("grok", provider_id, create=True),
        **{
            f"GROK_{vendor}_{surface}_ENABLED": "false"
            for vendor in ("CLAUDE", "CURSOR", "CODEX")
            for surface in ("SKILLS", "RULES", "AGENTS", "MCPS", "HOOKS", "SESSIONS")
        },
        "GROK_SUBAGENTS": "0",
        "GROK_MEMORY": "0",
        "GROK_SANDBOX": "off",
        "GROK_OFFICIAL_MARKETPLACE_AUTO_REGISTER": "0",
        "GROK_MCP_RECURSIVE_CONFIG_WATCH": "0",
        "GROK_MANAGED_MCPS_ENABLED": "false",
        "GROK_MANAGED_MCP_GATEWAY_TOOLS_ENABLED": "false",
        "GROK_ASK_USER_QUESTION": "0",
        "GROK_WORKFLOWS": "0",
        "GROK_GOAL": "0",
        "GROK_SESSION_SEARCH": "0",
        "GROK_SUBAGENT_BUNDLE": "0",
    }


def grok_command(cli_path: str, env: dict[str, str], *args: str, cwd: str | None = None):
    return run_process(
        [cli_path, *args], env=env, cwd=cwd or env["GROK_HOME"], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, errors="replace", timeout=GROK_CLI_TIMEOUT, check=False,
    )


def check_grok_version(cli_path: str, env: dict[str, str]) -> tuple[str | None, str | None]:
    try:
        result = grok_command(cli_path, env, "--version")
    except (OSError, subprocess.SubprocessError):
        return None, "无法运行 Grok Build 以核对版本"
    return _parse_version(result)


def _parse_version(result: subprocess.CompletedProcess[str]) -> tuple[str | None, str | None]:
    match = _VERSION.fullmatch(result.stdout.strip()) if result.returncode == 0 else None
    if match is None:
        return None, "无法识别 Grok Build 的版本输出"
    version = ".".join(match.groups())
    if tuple(map(int, match.groups())) < _MIN_VERSION:
        return version, f"Grok Build {version} 低于最低支持版本 1.0.62"
    return version, None


def _login_command(cli_path: str, env: dict[str, str]) -> str:
    return cli_login_command(cli_path, {"GROK_HOME": env["GROK_HOME"]}, "login")


def grok_login_reason(cli_path: str, env: dict[str, str]) -> str:
    return f"Grok Build 尚未登录。{run_hint(_login_command(cli_path, env))}"


def _login_status(code: int, lines: list[str]) -> str:
    if code == 0 and any(line.startswith("You are logged in with ") for line in lines):
        return "ready"
    if "You are not authenticated." in lines:
        return "unauthenticated"
    return "error"


def parse_grok_models(lines: list[str]) -> list[str]:
    lines = [strip_ansi_csi(line).strip() for line in lines]
    header = lines.index("Available models:")
    models = []
    for line in lines[header + 1:]:
        if not line:
            continue
        match = re.fullmatch(r"[*-]\s+(\S+)(?:\s+.*)?", line)
        if match is None:
            raise ValueError("invalid Grok model list")
        models.append(match.group(1))
    return models


def _probe(cli_path: str, model_name: str, provider_id: str | None) -> dict[str, Any]:
    version = None
    logged_in = False
    try:
        env = grok_env(provider_id)
    except CliProviderIdError:
        raise
    except (OSError, RuntimeError, ValueError):
        reason = "无法准备 Grok Build 专用配置目录"
    else:
        version, reason = check_grok_version(cli_path, env)
        if reason is None:
            try:
                # 在中性目录探测，避免把某个 DF 工作区的 Grok 项目配置带进来。
                models = grok_command(cli_path, env, "models", cwd=str(Path(env["GROK_HOME"]).parent.parent))
                lines = [line.strip() for line in models.stdout.splitlines()]
                status = _login_status(models.returncode, lines)
                if status == "ready":
                    logged_in = True
                elif status == "unauthenticated":
                    reason = grok_login_reason(cli_path, env)
                else:
                    reason = "无法核对 Grok Build 登录状态"
            except (OSError, subprocess.SubprocessError):
                reason = "无法核对 Grok Build 登录状态"
    return {
        "ok": logged_in, "provider_type": "cli_agent", "cli": "grok", "cli_path": cli_path,
        "version": version, "logged_in": logged_in, "model": model_name,
        "usage_accounting": "subscription", **({"reason": reason} if reason else {}),
    }


async def probe_grok(provider: dict[str, str], model_name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_probe, provider["cli_path"], model_name, provider.get("provider_id"))


async def inspect_grok(provider: dict[str, str], include_models: bool) -> dict[str, Any]:
    cli_path = provider["cli_path"]
    try:
        env = grok_env(provider.get("provider_id"))
    except CliProviderIdError as error:
        return inspection_result("error", reason=str(error))
    except (OSError, RuntimeError, ValueError):
        return inspection_result("error", reason="无法准备 Grok Build 专用配置目录")
    version = None
    try:
        with tempfile.TemporaryDirectory(prefix="df-grok-inspect-", **cleanup_options()) as cwd:
            options = {"cwd": cwd, "env": env, "timeout": GROK_CLI_TIMEOUT}
            version, reason = _parse_version(await inspection_command(cli_path, "--version", **options))
            if reason is not None:
                return inspection_result("error", version, reason=reason)
            output = await inspection_command(cli_path, "models", **options)
    except (OSError, TimeoutError):
        return inspection_result("error", version, reason="无法运行 Grok Build 检测命令或命令超时")
    lines = output.stdout.splitlines()
    status = _login_status(output.returncode, [strip_ansi_csi(line).strip() for line in lines])
    if status == "unauthenticated":
        return inspection_result(
            "unauthenticated", version,
            reason=grok_login_reason(cli_path, env), login_command=_login_command(cli_path, env),
        )
    if status != "ready":
        return inspection_result("error", version, reason="无法核对 Grok Build 登录状态")
    if not include_models:
        return inspection_result("ready", version)
    try:
        models = parse_grok_models(lines)
    except ValueError:
        return inspection_result("ready", version, models_error="无法解析 Grok Build 的模型列表")
    return inspection_result("ready", version, models=models)
