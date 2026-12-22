"""核对 Codex 本机版本和登录状态，不调用模型。"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import tempfile
from typing import Any

from .cli_home import CliProviderIdError, cli_home_env, cli_login_command, run_hint
from .inspection import inspection_command, inspection_result
from .process_tree import cleanup_options, run_process

CODEX_CLI_TIMEOUT = 15
_MIN_VERSION = (0, 172, 0)
_CODEX_VERSION = re.compile(r"codex-cli (\d+)\.(\d+)\.(\d+)(?:[-+][\w.+-]+)?")


def check_codex_version(cli_path: str, env: dict[str, str]) -> tuple[str | None, str | None]:
    try:
        result = run_process(
            [cli_path, "--version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, text=True, errors="replace", timeout=CODEX_CLI_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, "无法运行 Codex CLI 以核对版本"
    return _parse_version(result)


def _parse_version(result: subprocess.CompletedProcess[str]) -> tuple[str | None, str | None]:
    match = _CODEX_VERSION.fullmatch(result.stdout.strip()) if result.returncode == 0 else None
    if match is None:
        return None, "无法识别 Codex CLI 的版本输出"
    version = match.group(0).removeprefix("codex-cli ")
    if tuple(map(int, match.groups())) < _MIN_VERSION:
        return version, f"Codex CLI {version} 低于最低支持版本 0.172.0"
    return version, None


def _probe(cli_path: str, model_name: str, provider_id: str | None) -> dict[str, Any]:
    version = None
    logged_in = False
    try:
        home_env = cli_home_env("codex", provider_id, create=True)
    except CliProviderIdError:
        raise
    except (OSError, RuntimeError, ValueError):
        reason = "无法准备 Codex CLI 专用配置目录"
    else:
        env = {**os.environ, **home_env}
        version, reason = check_codex_version(cli_path, env)
    if reason is None:
        try:
            result = run_process(
                [cli_path, "login", "status"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=env, timeout=CODEX_CLI_TIMEOUT, check=False,
            )
            logged_in = result.returncode == 0
            if not logged_in:
                command = cli_login_command(cli_path, home_env, "login")
                reason = f"Codex CLI 尚未登录。{run_hint(command)}"
        except (OSError, subprocess.SubprocessError):
            reason = "无法核对 Codex CLI 登录状态"
    return {
        "ok": logged_in,
        "provider_type": "cli_agent",
        "cli": "codex",
        "cli_path": cli_path,
        "version": version,
        **({"reason": reason} if reason else {}),
        "logged_in": logged_in,
        "model": model_name,
        "usage_accounting": "subscription",
    }


async def probe_codex(provider: dict[str, str], model_name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_probe, provider["cli_path"], model_name, provider.get("provider_id"))


async def inspect_codex(provider: dict[str, str], include_models: bool) -> dict[str, Any]:
    from .codex_rpc import CodexDisconnected, CodexRpcError, list_codex_models

    cli_path = provider["cli_path"]
    try:
        home_env = cli_home_env("codex", provider.get("provider_id"), create=True)
    except CliProviderIdError as error:
        return inspection_result("error", reason=str(error))
    except (OSError, RuntimeError, ValueError):
        return inspection_result("error", reason="无法准备 Codex CLI 专用配置目录")
    env = {**os.environ, **home_env}
    version = None
    try:
        with tempfile.TemporaryDirectory(prefix="df-codex-inspect-", **cleanup_options()) as cwd:
            options = {"cwd": cwd, "env": env, "timeout": CODEX_CLI_TIMEOUT}
            version, reason = _parse_version(await inspection_command(cli_path, "--version", **options))
            if reason is not None:
                return inspection_result("error", version, reason=reason)
            output = await inspection_command(cli_path, "login", "status", **options)
            lines = [line.strip() for line in (output.stdout + "\n" + output.stderr).splitlines()]
            if output.returncode == 1 and "Not logged in" in lines:
                command = cli_login_command(cli_path, home_env, "login")
                return inspection_result(
                    "unauthenticated", version, reason=f"Codex CLI 尚未登录。{run_hint(command)}",
                    login_command=command,
                )
            if output.returncode != 0 or not any(line.startswith("Logged in using ") for line in lines):
                return inspection_result("error", version, reason="无法核对 Codex CLI 登录状态")
            if not include_models:
                return inspection_result("ready", version)
            try:
                models = await list_codex_models(cli_path, cwd, env)
            except TimeoutError:
                return inspection_result("ready", version, models_error="拉取 Codex CLI 模型超时")
            except (CodexDisconnected, CodexRpcError, OSError, ValueError, KeyError, TypeError):
                return inspection_result("ready", version, models_error="无法读取 Codex app-server 的模型列表")
            return inspection_result("ready", version, models=models)
    except (OSError, TimeoutError):
        return inspection_result("error", version, reason="无法运行 Codex CLI 检测命令或命令超时")
