"""Resolve the private configuration directory shared by CLI launch and login checks."""
from __future__ import annotations

import os
import re
import shlex
from pathlib import Path

from src.extension_api import CliRuntimeError

from . import process_tree
from .antigravity_launch import account_directory

_CLI_HOMES = {
    "codex": ("DF_CODEX_HOME", "CODEX_HOME", ".codex-determinflow"),
    "grok": ("DF_GROK_HOME", "GROK_HOME", ".grok-determinflow"),
    "claude": ("DF_CLAUDE_HOME", "CLAUDE_CONFIG_DIR", ".claude-determinflow"),
    "cursor": ("DF_CURSOR_HOME", "HOME", ".cursor-determinflow"),
    "antigravity": ("DF_ANTIGRAVITY_HOME", "GEMINI_HOME", ".antigravity-determinflow"),
}


class CliProviderIdError(CliRuntimeError):
    code = "runtime_unavailable"


def cli_home_env(cli: str, provider_id: str | None, *, create: bool = False) -> dict[str, str]:
    if provider_id is None:
        raise CliProviderIdError("CLI 配置缺少 Provider ID，需要更新 DeterminFlow Core")
    if not isinstance(provider_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", provider_id):
        raise CliProviderIdError("CLI Provider ID 格式无效")

    override, variable, default = _CLI_HOMES[cli]
    if cli == "antigravity":
        parent = Path(os.environ.get(override) or Path.home() / default).expanduser()
        return {variable: str(account_directory(parent / provider_id, create=create))}
    user_home = Path.home().resolve()
    parent = Path(os.environ.get(override) or user_home / default).expanduser().resolve()
    path = parent / provider_id
    resolved = path.resolve()
    personal_homes = (".codex", ".claude", ".gemini", ".agents")
    if cli == "grok":
        personal_homes += (".grok",)
    if cli == "cursor":
        personal_homes += (".cursor",)
        if user_home in (parent, resolved):
            raise ValueError("DF Cursor 专用目录不能使用真实主目录")
    if any(resolved.is_relative_to((user_home / name).resolve()) for name in personal_homes):
        raise ValueError("DF CLI 专用目录不能指向个人 CLI 配置目录")
    if path.is_symlink():
        raise ValueError("DF CLI 账号目录不能使用符号链接")
    if create:
        create_cli_home(path)
    else:
        _check_account_directory_name(path)
    return {variable: str(path)}


def _check_account_directory_name(path: Path) -> None:
    # Case-insensitive filesystems can resolve two distinct Provider IDs to the same directory.
    if path.exists() and path.name not in os.listdir(path.parent):
        raise ValueError("DF CLI 账号目录与其他目录仅大小写不同")


def create_cli_home(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.mkdir(mode=0o700, exist_ok=True)
    _check_account_directory_name(path)


def cli_argv(cli_path: str, home_env: dict[str, str], *args: str) -> list[str]:
    if process_tree.WINDOWS:
        command = process_tree.powershell_command([cli_path, *args], home_env)
        return ["powershell.exe", "-NoProfile", "-Command", command]
    variable, path = next(iter(home_env.items()))
    return ["env", f"{variable}={path}", cli_path, *args]


def cli_login_command(cli_path: str, home_env: dict[str, str], *args: str) -> str:
    if process_tree.WINDOWS:
        # Detection has already created the account directory.
        return process_tree.powershell_command([cli_path, *args], home_env)
    path = Path(next(iter(home_env.values())))
    mkdir = shlex.join(["mkdir", "-p", "-m", "700", str(path.parent), str(path)])
    return f"{mkdir} && {shlex.join(cli_argv(cli_path, home_env, *args))}"


def terminal_name() -> str:
    return " PowerShell " if process_tree.WINDOWS else "终端"


def terminal_command(argv: list[str]) -> str:
    return process_tree.powershell_command(argv) if process_tree.WINDOWS else shlex.join(argv)


def run_hint(command: str) -> str:
    return f"请在 PowerShell 中运行 `{command}`" if process_tree.WINDOWS else f"请运行 `{command}`"
