"""Cursor Agent identity and login checks in the dedicated process home."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from sys import platform
from typing import Any

from src.extension_api import CliRuntimeError

from .cli_home import CliProviderIdError, cli_home_env, create_cli_home, terminal_command, terminal_name
from .inspection import inspection_command, inspection_result, strip_ansi_csi
from .process_tree import cleanup_options, run_process

CURSOR_CLI_TIMEOUT = 15
_MIN_VERSION = (2026, 10, 16)
_VERSION = re.compile(r"(\d{4})\.(\d{2})\.(\d{2})-[0-9a-f]{7,40}")


def cursor_env(provider_id: str | None) -> dict[str, str]:
    try:
        home_env = cli_home_env("cursor", provider_id)
        home = Path(home_env["HOME"])
        if platform == "darwin":
            _prepare_macos_home(home)
        else:
            create_cli_home(home)
    except CliRuntimeError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise CliRuntimeError("无法准备 Cursor Agent 专用主目录", code="runtime_unavailable") from None
    return {**os.environ, **home_env}


def _prepare_macos_home(home: Path) -> None:
    import pwd

    try:
        user_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        target = user_home / "Library" / "Keychains"
        if user_home.resolve() in (home.parent, home) or any(
            home.is_relative_to(path.resolve()) for path in (target, user_home / ".cursor", user_home / ".claude")
        ):
            raise CliRuntimeError("Cursor Agent 专用主目录指向个人目录", code="runtime_unavailable")
        create_cli_home(home)
        library = home / "Library"
        if library.is_symlink():
            raise CliRuntimeError("Cursor Agent 专用目录的 Library 必须是实际目录", code="runtime_unavailable")
        library.mkdir(mode=0o700, exist_ok=True)

        link = library / "Keychains"
        try:
            link.symlink_to(target, target_is_directory=True)
        except FileExistsError:
            if not link.is_symlink() or os.path.normpath(library / link.readlink()) != os.path.normpath(target):
                raise CliRuntimeError(
                    "Cursor Agent 专用目录的 Library/Keychains 已存在，须为指向当前用户钥匙串目录的符号链接",
                    code="runtime_unavailable",
                ) from None
    except (KeyError, OSError):
        raise CliRuntimeError(
            "无法准备 Cursor Agent 专用目录的 Library/Keychains 符号链接", code="runtime_unavailable",
        ) from None


def _command(cli_path: str, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return run_process(
        [cli_path, *args], cwd=env["HOME"], env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, errors="replace", timeout=CURSOR_CLI_TIMEOUT, check=False,
    )


def check_cursor_version(cli_path: str, env: dict[str, str]) -> tuple[str | None, str | None]:
    try:
        output = _command(cli_path, env, "--version")
    except (OSError, subprocess.SubprocessError):
        return None, "无法运行 Cursor Agent，请检查 cli_path 是否指向 cursor-agent"
    return _parse_version(output)


def _parse_version(output: subprocess.CompletedProcess[str]) -> tuple[str | None, str | None]:
    version = output.stdout.strip()
    match = _VERSION.fullmatch(version) if output.returncode == 0 else None
    if match is None:
        return None, "cli_path 未指向可识别的 Cursor Agent，请配置 cursor-agent 的实际路径"
    if tuple(map(int, match.groups())) < _MIN_VERSION:
        return version, f"Cursor Agent {version} 低于最低支持版本 2026.10.16"
    return version, None


def cursor_login_reason() -> str:
    return "Cursor Agent 尚未登录。请在平常的终端运行 `cursor-agent login`"


def _login_status(output: subprocess.CompletedProcess[str]) -> str | None:
    if output.returncode == 0:
        payload = json.loads(output.stdout)
        if isinstance(payload, dict):
            status = payload.get("status")
            if isinstance(status, str):
                return status
    return None


def check_cursor_login(cli_path: str, env: dict[str, str]) -> str | None:
    try:
        status = _login_status(_command(cli_path, env, "status", "--format", "json"))
        if status == "authenticated":
            return None
        if status in ("unauthenticated", "partially-authenticated"):
            return cursor_login_reason()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "无法核对 Cursor Agent 登录状态"


def _probe(cli_path: str, model_name: str, provider_id: str | None) -> dict[str, Any]:
    version = None
    try:
        env = cursor_env(provider_id)
    except CliProviderIdError:
        raise
    except CliRuntimeError as error:
        reason = str(error)
    else:
        version, reason = check_cursor_version(cli_path, env)
        if reason is None:
            reason = check_cursor_login(cli_path, env)
    return {
        "ok": reason is None, "provider_type": "cli_agent", "cli": "cursor", "cli_path": cli_path,
        "version": version, "logged_in": reason is None, "model": model_name,
        "usage_accounting": "subscription", **({"reason": reason} if reason else {}),
    }


async def probe_cursor(provider: dict[str, str], model_name: str) -> dict[str, Any]:
    return await asyncio.to_thread(_probe, provider["cli_path"], model_name, provider.get("provider_id"))


def parse_cursor_models(output: str) -> list[str]:
    models = []
    has_header = False
    for line in strip_ansi_csi(output).splitlines():
        line = line.strip()
        model, separator, _description = line.partition(" - ")
        if separator and model and not any(char.isspace() for char in model):
            models.append(model)
        elif line.rstrip(":") == "Available models":
            has_header = True
    if not models and not has_header:
        raise ValueError("missing Cursor model list")
    return models


async def inspect_cursor(provider: dict[str, str], include_models: bool) -> dict[str, Any]:
    cli_path = provider["cli_path"]
    try:
        env = cursor_env(provider.get("provider_id"))
    except CliRuntimeError as error:
        return inspection_result("error", reason=str(error))
    version = None
    try:
        with tempfile.TemporaryDirectory(prefix="df-cursor-inspect-", **cleanup_options()) as cwd:
            options = {"cwd": cwd, "env": env, "timeout": CURSOR_CLI_TIMEOUT}
            version, reason = _parse_version(await inspection_command(cli_path, "--version", **options))
            if reason is not None:
                return inspection_result("error", version, reason=reason)
            status = _login_status(await inspection_command(cli_path, "status", "--format", "json", **options))
            if status in ("unauthenticated", "partially-authenticated"):
                command = terminal_command([cli_path, "login"])
                return inspection_result(
                    "unauthenticated", version,
                    reason=f"Cursor Agent 尚未登录。请在平常的{terminal_name()}运行 `{command}`",
                    login_command=command,
                )
            if status != "authenticated":
                return inspection_result("error", version, reason="无法核对 Cursor Agent 登录状态")
            if not include_models:
                return inspection_result("ready", version)
            try:
                output = await inspection_command(cli_path, "models", **options)
                if output.returncode != 0:
                    raise ValueError("Cursor models command failed")
                models = parse_cursor_models(output.stdout)
            except TimeoutError:
                return inspection_result("ready", version, models_error="拉取 Cursor Agent 模型超时")
            except (OSError, ValueError):
                return inspection_result("ready", version, models_error="无法读取 Cursor Agent 的模型列表")
            return inspection_result("ready", version, models=models)
    except (OSError, TimeoutError, ValueError):
        return inspection_result("error", version, reason="无法核对 Cursor Agent 的版本或登录状态")
