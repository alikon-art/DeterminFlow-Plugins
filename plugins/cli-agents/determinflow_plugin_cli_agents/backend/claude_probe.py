"""Claude Code 本机版本和登录状态探测，不发起推理。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
from typing import Any

from src.extension_api import CliRuntimeError

from .claude_launch import claude_executable
from .cli_home import CliProviderIdError, cli_home_env, cli_login_command, run_hint
from .inspection import inspection_command, inspection_result
from .process_tree import cleanup_options, run_process

_PROBE_TIMEOUT_SECONDS = 15
_CLAUDE_VERSION = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+) \(Claude Code\)")


def _run(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    completed = run_process(
        argv, env=env, capture_output=True, text=True, timeout=_PROBE_TIMEOUT_SECONDS, check=False,
    )
    return completed.returncode, (completed.stdout or "").strip()


def cli_version(cli_path: str, env: dict[str, str]) -> str | None:
    try:
        code, output = _run([cli_path, "-v"], env)
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_version(code, output)


def _parse_version(code: int, output: str) -> str | None:
    match = _CLAUDE_VERSION.fullmatch(output) if code == 0 else None
    return match.group(1) if match else None


def cli_auth_status(cli_path: str, env: dict[str, str]) -> dict[str, Any]:
    """读取本机登录态；只调用官方 CLI 本体，不提取任何凭据。"""
    try:
        code, output = _run([cli_path, "auth", "status", "--json"], env)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"logged_in": False, "error": type(exc).__name__}
    return _parse_auth_status(code, output)


def _parse_auth_status(code: int, output: str, *, strict: bool = False) -> dict[str, Any]:
    # Claude returns exit 1 with structured JSON when it explicitly reports logged out.
    if code != 0 and not (strict and code == 1):
        return {"logged_in": False, "error": f"exit {code}"}
    try:
        payload = json.loads(output) if output else {}
    except json.JSONDecodeError:
        return {"logged_in": False, "error": "unparsable"}
    if not isinstance(payload, dict):
        return {"logged_in": False, "error": "unparsable"}
    logged_in = payload.get("loggedIn")
    if logged_in is None:
        logged_in = payload.get("logged_in")
    if logged_in is None:
        method = payload.get("authMethod") or payload.get("auth_method")
        if strict and not isinstance(method, str):
            return {"logged_in": False, "error": "unparsable"}
        logged_in = method not in (None, "", "none")
    if strict and (type(logged_in) is not bool or (code != 0 and logged_in)):
        return {"logged_in": False, "error": "unparsable"}
    result: dict[str, Any] = {"logged_in": bool(logged_in)}
    for key in ("authMethod", "auth_method", "subscriptionType", "subscription_type"):
        if key in payload:
            result[key] = payload[key]
    return result


def _probe(cli_path: str, model_name: str, provider_id: str | None) -> dict[str, Any]:
    version = None
    auth: dict[str, Any] = {"logged_in": False}
    reason = None
    try:
        home_env = cli_home_env("claude", provider_id, create=True)
    except CliProviderIdError:
        raise
    except (OSError, RuntimeError, ValueError):
        reason = "无法准备 Claude Code 专用配置目录"
    else:
        try:
            executable = claude_executable(cli_path)
        except CliRuntimeError as error:
            reason = str(error)
    if reason is None:
        env = {**os.environ, **home_env}
        version = cli_version(executable, env)
        auth = cli_auth_status(executable, env)
        if version is None:
            reason = "无法识别 Claude Code 的版本输出"
        elif not auth["logged_in"]:
            command = cli_login_command(executable, home_env, "auth", "login")
            reason = f"Claude Code 尚未登录。{run_hint(command)}"
    return {
        "ok": bool(version) and bool(auth.get("logged_in")),
        "provider_type": "cli_agent",
        "cli": "claude",
        "cli_path": cli_path,
        "version": version,
        **({"reason": reason} if reason else {}),
        "logged_in": bool(auth.get("logged_in")),
        "auth": auth,
        "model": model_name,
        "usage_accounting": "subscription",
    }


async def probe_claude(provider: dict[str, str], model_name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_probe, provider["cli_path"], model_name, provider.get("provider_id"))


async def inspect_claude(provider: dict[str, str], include_models: bool) -> dict[str, Any]:
    try:
        cli_path = claude_executable(provider.get("cli_path"))
    except CliRuntimeError as error:
        return inspection_result("error", reason=str(error))
    try:
        home_env = cli_home_env("claude", provider.get("provider_id"), create=True)
    except CliProviderIdError as error:
        return inspection_result("error", reason=str(error))
    except (OSError, RuntimeError, ValueError):
        return inspection_result("error", reason="无法准备 Claude Code 专用配置目录")
    env = {**os.environ, **home_env}
    version = None
    try:
        with tempfile.TemporaryDirectory(prefix="df-claude-inspect-", **cleanup_options()) as cwd:
            options = {"cwd": cwd, "env": env, "timeout": _PROBE_TIMEOUT_SECONDS}
            output = await inspection_command(cli_path, "-v", **options)
            version = _parse_version(output.returncode, output.stdout.strip())
            if version is None:
                return inspection_result("error", reason="无法识别 Claude Code 的版本输出")
            output = await inspection_command(cli_path, "auth", "status", "--json", **options)
    except (OSError, TimeoutError):
        return inspection_result("error", version, reason="无法运行 Claude Code 检测命令或命令超时")
    auth = _parse_auth_status(output.returncode, output.stdout.strip(), strict=True)
    if "error" in auth:
        return inspection_result("error", version, reason="无法核对 Claude Code 登录状态")
    if not auth["logged_in"]:
        command = cli_login_command(cli_path, home_env, "auth", "login")
        return inspection_result(
            "unauthenticated", version, reason=f"Claude Code 尚未登录。{run_hint(command)}",
            login_command=command,
        )
    return inspection_result("ready", version)
