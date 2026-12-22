"""Start CLI subprocesses and end their process trees on POSIX and Windows.

Standard library only: the standalone Antigravity login script imports this module without Core.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from typing import Any, Sequence

WINDOWS = sys.platform == "win32"

_WINDOWS_SUFFIXES = (".exe", ".cmd", ".bat")
_CMD_METACHARACTERS = re.compile(r'[()\[\]%!^"`<>&|;, *?]')
_CMD_LINE_LIMIT = 8191
_WINDOWS_KILL_TIMEOUT = 5


def executable_names(program: str) -> tuple[str, ...]:
    """File names Core searches for. An .exe anywhere on PATH is preferred to npm's .cmd shim."""
    return tuple(program + suffix for suffix in _WINDOWS_SUFFIXES) if WINDOWS else (program,)


def resolve_executable(path: str) -> str:
    """On Windows, replace a path without a program suffix, such as npm's sh shim, by its runnable sibling."""
    if WINDOWS and not path.lower().endswith((*_WINDOWS_SUFFIXES, ".com")):
        for suffix in _WINDOWS_SUFFIXES:
            if found := shutil.which(path + suffix):
                return found
    return path


def _cmd_escape(text: str) -> str:
    return _CMD_METACHARACTERS.sub(r"^\g<0>", text)


def _batch_command_line(argv: Sequence[str]) -> str:
    """Quote for `cmd.exe /c`, which Python's list quoting does not cover.

    Arguments are escaped twice: cmd parses them once here and again where the shim forwards `%*`.
    """
    if any(char in arg for arg in argv for char in "\r\n\0"):
        raise OSError("Windows 批处理程序的参数不能包含换行")
    parts = [_cmd_escape(argv[0])]
    for arg in argv[1:]:
        quoted = re.sub(r'(\\*)"', r'\1\1\\"', arg)
        quoted = '"' + re.sub(r"(\\+)$", r"\1\1", quoted) + '"'
        parts.append(_cmd_escape(_cmd_escape(quoted)))
    line = " ".join(parts)
    if len(line) + len(os.environ.get("ComSpec", "")) + len(' /c ""') > _CMD_LINE_LIMIT:
        raise OSError("Windows 批处理程序的命令行超过 cmd.exe 的长度上限")
    return line


def _popen_command(argv: Sequence[str]) -> tuple[list[str] | str, bool]:
    """Return Popen's `args` and `shell`. Batch files cannot be created as a process directly."""
    if not WINDOWS:
        return list(argv), False
    command = [resolve_executable(argv[0]), *argv[1:]]
    if command[0].lower().endswith((".cmd", ".bat")):
        return _batch_command_line(command), True
    return command, False


def _creation_flags() -> int:
    # Same flags as Core: without CREATE_NO_WINDOW, a CLI can open a visible console window.
    return subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP


async def start_process(*argv: str, new_session: bool = False, **options: Any) -> asyncio.subprocess.Process:
    """Start a CLI. Windows always gets a new process group and no window; POSIX gets a new session on request."""
    if not WINDOWS:
        return await asyncio.create_subprocess_exec(*argv, start_new_session=new_session, **options)
    options["creationflags"] = _creation_flags()
    command, shell = _popen_command(argv)
    if shell:
        return await asyncio.create_subprocess_shell(command, **options)
    return await asyncio.create_subprocess_exec(*command, **options)


def run_process(argv: Sequence[str], *, timeout: float, **options: Any) -> subprocess.CompletedProcess[str]:
    """`subprocess.run` whose timeout also ends the tree on Windows.

    There, `subprocess.run` kills only the shim, then waits for pipes its child still holds open.
    """
    if not WINDOWS:
        return subprocess.run(argv, timeout=timeout, **options)
    check = options.pop("check", False)
    if options.pop("capture_output", False):
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if options.pop("text", False):
        # The CLIs write UTF-8, not the Windows code page.
        options.update(encoding="utf-8", errors="replace")
    command, shell = _popen_command(argv)
    process = subprocess.Popen(command, shell=shell, creationflags=_creation_flags(), **options)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        end_process_tree(process, force=True, group=True)
        with suppress(subprocess.TimeoutExpired):
            process.communicate(timeout=_WINDOWS_KILL_TIMEOUT)
        raise
    result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def replace_process(argv: Sequence[str], env: dict[str, str]) -> None:
    """Hand the terminal to an interactive command and exit with its status."""
    if not WINDOWS:
        os.execve(argv[0], argv, env)
    # Windows' exec returns to the terminal at once, so wait for the command instead.
    command, shell = _popen_command(argv)
    raise SystemExit(subprocess.call(command, shell=shell, env=env))


def is_group_leader(process: Any) -> bool:
    return WINDOWS or os.getpgid(process.pid) == process.pid


def end_process_tree(process: Any, *, force: bool, group: bool) -> None:
    """Ask a process tree to stop, or kill it when `force` is set.

    `group` says whether the process leads its own POSIX group; otherwise only the process is signalled.
    Windows always acts on the tree. It must run before the root exits: the tree cannot be found afterwards.
    """
    with suppress(ProcessLookupError):
        if WINDOWS:
            _end_windows_tree(process, force=force)
        elif group:
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            process.kill()
        else:
            process.terminate()


def _end_windows_tree(process: Any, *, force: bool) -> None:
    if process.returncode is not None:
        # Windows may already have given this PID to another program.
        return
    if not force:
        # Best effort: this only reaches processes on our console, and CREATE_NO_WINDOW gives the CLI
        # its own. Closing stdin is the real graceful step; the caller forces the tree after its usual wait.
        with suppress(OSError):
            process.send_signal(signal.CTRL_BREAK_EVENT)
        return
    taskkill = os.environ.get("SystemRoot", r"C:\Windows") + r"\System32\taskkill.exe"
    try:
        # Blocking keeps the kill atomic when the calling task is cancelled again.
        subprocess.run(
            [taskkill, "/T", "/F", "/PID", str(process.pid)], check=True, timeout=_WINDOWS_KILL_TIMEOUT,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        with suppress(OSError):
            process.kill()


def cleanup_options() -> dict[str, bool]:
    """TemporaryDirectory options. Windows cannot delete a directory a stopping process still uses."""
    return {"ignore_cleanup_errors": True} if WINDOWS else {}


def powershell_command(argv: Sequence[str], env: dict[str, str] | None = None) -> str:
    """A command line for the user to paste into PowerShell."""
    def quote(text: str) -> str:
        return "'" + re.sub("['‘’‚‛]", r"\g<0>\g<0>", text) + "'"

    assignments = "".join(f"$env:{name} = {quote(value)}; " for name, value in (env or {}).items())
    return f"{assignments}& {' '.join(quote(arg) for arg in argv)}"
