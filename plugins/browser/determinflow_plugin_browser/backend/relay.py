"""Standalone relay between agent-browser and Chrome, and watchdog of the backend.

Usage: relay.py <backend pid> <chrome pid> <chrome endpoint> <agent-browser> <state file>

It keeps the browser from taking the user's focus: the two commands that raise a tab are answered here
and new tabs open in the background. Everything else passes unchanged. When the backend is gone, it
closes Chrome normally, so that fresh logins reach the disk, stops agent-browser and exits.
"""

from __future__ import annotations

import asyncio
import http
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import cdp
    import osutil
else:
    from . import cdp, osutil

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

RAISING = ("Target.activateTarget", "Page.bringToFront")
INTERCEPTED = (*RAISING, "Target.createTarget")
# A page may only open a tab within a few seconds of an input event.
INPUT_WINDOW_SECONDS = 5


class FocusKeeper:
    """Chrome comes forward when a page opens a tab. Return to the window the user was in."""

    def __init__(self, chrome_pid: int) -> None:
        self._chrome = chrome_pid
        self._home: tuple[int, int] | None = None
        self._sampled = float("-inf")

    async def before_input(self) -> None:
        if time.monotonic() - self._sampled > 1:
            self._home = await asyncio.to_thread(osutil.front)
            self._sampled = time.monotonic()

    async def after_popup(self) -> None:
        home = self._home
        if home is None or home[0] == self._chrome or time.monotonic() - self._sampled > INPUT_WINDOW_SECONDS:
            return
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            current = await asyncio.to_thread(osutil.front)
            if current and current[0] == self._chrome:
                await asyncio.to_thread(osutil.activate, home[1])
                return
            await asyncio.sleep(0.03)


def intercept(message: str | bytes) -> tuple[str | bytes | None, str | None]:
    """(message for Chrome, reply to the suite); exactly one of them is set."""
    if not isinstance(message, str) or not any(name in message for name in INTERCEPTED):
        return message, None
    request = json.loads(message)
    if request.get("method") in RAISING:
        return None, json.dumps({key: request[key] for key in ("id", "sessionId") if key in request} | {"result": {}})
    if request.get("method") == "Target.createTarget":
        request.setdefault("params", {})["background"] = True
        return json.dumps(request), None
    return message, None


def _is_input(message: str | bytes) -> bool:
    return isinstance(message, str) and '"Input.dispatch' in message and (
        '"mousePressed"' in message or '"keyDown"' in message or '"rawKeyDown"' in message)


def _is_popup(message: str | bytes) -> bool:
    if not isinstance(message, str) or not message.startswith('{"method":"Target.targetCreated"'):
        return False
    target = json.loads(message)["params"]["targetInfo"]
    return target.get("type") == "page" and bool(target.get("openerId"))


def start_server(endpoint: str, focus: FocusKeeper | None = None):
    """Serve the endpoint's own path on a free local port; web pages, which send an Origin, are refused."""
    path = urlsplit(endpoint).path
    background: set[asyncio.Task] = set()

    def check_path(connection, request):
        return None if request.path == path else connection.respond(http.HTTPStatus.NOT_FOUND, "")

    async def relay(client) -> None:
        async with connect(endpoint, proxy=None, max_size=None, ping_interval=None, compression=None) as chrome:
            async def upstream() -> None:
                async for message in client:
                    if focus is not None and _is_input(message):
                        await focus.before_input()
                    forward, reply = intercept(message)
                    await (chrome.send(forward) if reply is None else client.send(reply))

            async def downstream() -> None:
                async for message in chrome:
                    if focus is not None and _is_popup(message):
                        task = asyncio.create_task(focus.after_popup())
                        background.add(task)
                        task.add_done_callback(background.discard)
                    await client.send(message)

            tasks = [asyncio.create_task(upstream()), asyncio.create_task(downstream())]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    return serve(relay, "127.0.0.1", 0, origins=[None], process_request=check_path,
                 max_size=None, ping_interval=None, compression=None)


def shut_down(chrome_pid: int, endpoint: str, suite: str) -> None:
    try:
        cdp.command(endpoint, "Browser.close")
        osutil.wait_for_exit(chrome_pid, 10)
    except Exception:
        logging.exception("closing the browser failed")
    for arguments in (["dashboard", "stop"], ["close"]):
        try:
            subprocess.run([suite, *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10,
                           creationflags=osutil.CREATE_NO_WINDOW if osutil.WINDOWS else 0)
        except Exception:
            logging.exception("stopping agent-browser failed")


async def main(backend_pid: int, chrome_pid: int, endpoint: str, suite: str, state_file: Path) -> None:
    gone = asyncio.Event()
    loop = asyncio.get_running_loop()

    def watch() -> None:
        osutil.wait_for_exit(backend_pid)
        loop.call_soon_threadsafe(gone.set)

    threading.Thread(target=watch, daemon=True).start()
    async with start_server(endpoint, FocusKeeper(chrome_pid)) as server:
        temporary = state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps({"pid": os.getpid(), "port": server.sockets[0].getsockname()[1]}))
        os.replace(temporary, state_file)
        await gone.wait()
        await asyncio.to_thread(shut_down, chrome_pid, endpoint, suite)
        state_file.unlink(missing_ok=True)
        os._exit(0)


if __name__ == "__main__":
    state = Path(sys.argv[5])
    logging.basicConfig(filename=state.with_suffix(".log"), filemode="w", level=logging.WARNING)
    asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4], state))
