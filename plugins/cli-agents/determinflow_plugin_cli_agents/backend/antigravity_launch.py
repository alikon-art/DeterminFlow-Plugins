"""Filesystem checks and launch settings shared with the standalone login script."""
from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from . import process_tree

APP_DATA_DIR = "antigravity-acp"
DELEGATION_TOOLS = ("define_subagent", "invoke_subagent", "swarm", "run_workflow")
BLOCKED_TOOLS = ("ask_question", *DELEGATION_TOOLS)
_PREFIXES = ("GEMINI_", "GOOGLE_", "AGY_")
_REMOVED = {"GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT", "BROWSER", "DISPLAY", "WAYLAND_DISPLAY"}
_PERSONAL = (".codex", ".claude", ".gemini", ".agents")


def _check_private_dir(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Antigravity 专用目录必须是真实目录，不能使用符号链接")
    # Windows has no owner or mode bits here; the user's profile ACL protects the directory.
    if process_tree.WINDOWS:
        return
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Antigravity 专用目录必须属于当前用户，权限为 0700")


def _check_name(path: Path) -> None:
    try:
        names = os.listdir(path.parent)
    except FileNotFoundError:
        return
    if any(name != path.name and name.casefold() == path.name.casefold() for name in names):
        raise ValueError("Antigravity 专用目录与其他目录仅大小写不同")


def account_directory(path: Path, *, create: bool) -> Path:
    account = Path(os.path.abspath(path.expanduser()))
    parent = account.parent
    for directory in (parent, account):
        _check_private_dir(directory)
    user_home = Path.home().resolve()
    resolved = account.resolve()
    if user_home in (resolved, parent.resolve()) or any(
        resolved.is_relative_to((user_home / name).resolve()) for name in _PERSONAL
    ):
        raise ValueError("Antigravity 专用目录不能指向个人主目录或个人 CLI 配置目录")
    for directory in (parent, account):
        _check_name(directory)
        if create:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            _check_private_dir(directory)
            _check_name(directory)
    return account.resolve()


def launch_arguments(cli_path: str, account: Path, *, login: bool = False) -> list[str]:
    argv = [cli_path, "acp", "--gemini-dir", str(account), "--app-data-dir", APP_DATA_DIR, "--disable-telemetry"]
    if login:
        argv.append("--login")
    return argv


def launch_environment(account: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _REMOVED and not key.startswith(_PREFIXES)}
    env.update(
        GEMINI_HOME=str(account),
        AGY_CLI_DISABLE_AUTO_UPDATE="true",
        PYTHONUNBUFFERED="1",
        AGY_CLI_FORCE_FILE_TOKEN_STORAGE="1",
        SSH_CONNECTION="127.0.0.1 0 127.0.0.1 0",
    )
    return env


def account_has_token(account: Path) -> bool:
    app_data = account / APP_DATA_DIR
    try:
        return stat.S_ISDIR(app_data.lstat().st_mode) and stat.S_ISREG(
            (app_data / "antigravity-oauth-token").lstat().st_mode
        )
    except FileNotFoundError:
        return False


def ensure_account_hook(account: Path) -> None:
    config = account / "config"
    config.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(config.lstat().st_mode):
        raise ValueError("Antigravity config 必须是真实目录，不能使用符号链接")

    path = config / "hooks.json"
    script = Path(__file__).with_name("antigravity_hook.py").resolve()
    argv = [sys.executable, str(script)]
    command = subprocess.list2cmdline(argv) if process_tree.WINDOWS else shlex.join(argv)
    data = (json.dumps({
        "determinflow": {"PreToolUse": [{
            "matcher": "^(?:" + "|".join(BLOCKED_TOOLS) + ")$",
            "hooks": [{"type": "command", "command": command, "timeout": 10}],
        }]},
    }, indent=2) + "\n").encode()
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Antigravity hooks.json 必须是普通文件，不能使用符号链接")
        if info.st_size == len(data):
            # O_NOFOLLOW also protects a reader racing a replacement of the final path.
            # Windows lacks these flags and needs O_BINARY to read the bytes unchanged.
            flags = os.O_BINARY if process_tree.WINDOWS else os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path, os.O_RDONLY | flags)
            with os.fdopen(fd, "rb") as existing:
                if stat.S_ISREG(os.fstat(existing.fileno()).st_mode) and existing.read(len(data) + 1) == data:
                    return

    with tempfile.NamedTemporaryFile(dir=config, prefix=".hooks-", delete=False) as temporary:
        scratch = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.close()
            os.replace(scratch, path)
        finally:
            scratch.unlink(missing_ok=True)
