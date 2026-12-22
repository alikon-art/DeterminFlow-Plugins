"""Results and isolated subprocesses for CLI provider inspection."""
from __future__ import annotations

import asyncio
import re
import signal
import subprocess
from contextlib import suppress
from os import killpg
from typing import Any, Literal

_ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def strip_ansi_csi(text: str) -> str:
    return _ANSI_CSI.sub("", text)


def inspection_result(
    status: Literal["ready", "unauthenticated", "error"],
    version: str | None = None,
    *,
    reason: str | None = None,
    login_command: str | None = None,
    models: list[str] | None = None,
    models_error: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status, "version": version, "reason": reason, "login_command": login_command,
        "models": models, "models_error": models_error,
    }


def kill_inspection_group(process: asyncio.subprocess.Process) -> None:
    # The process was launched as a session leader, even if it already exited.
    with suppress(ProcessLookupError):
        killpg(process.pid, signal.SIGKILL)


async def start_inspection_process(*argv: str, **options: Any) -> asyncio.subprocess.Process:
    start = asyncio.create_task(asyncio.create_subprocess_exec(*argv, start_new_session=True, **options))
    try:
        return await asyncio.shield(start)
    except asyncio.CancelledError:
        # Cancellation can land between spawning the executable and getting its process handle.
        with suppress(OSError):
            process = await start
            kill_inspection_group(process)
            await process.communicate()
        raise


async def inspection_command(
    cli_path: str, *args: str, cwd: str, env: dict[str, str], timeout: float,
) -> subprocess.CompletedProcess[str]:
    command_env = env.copy()
    command_env.pop("FORCE_COLOR", None)
    command_env.pop("CLICOLOR_FORCE", None)
    command_env["NO_COLOR"] = "1"
    async with asyncio.timeout(timeout):
        process = await start_inspection_process(
            cli_path, *args, cwd=cwd, env=command_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            kill_inspection_group(process)
            await process.communicate()
            raise
        else:
            kill_inspection_group(process)
    return subprocess.CompletedProcess(
        [cli_path, *args], process.returncode,
        stdout.decode(errors="replace"), stderr.decode(errors="replace"),
    )
