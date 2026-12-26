"""Starts, reconnects and closes the real Chrome together with agent-browser and the relay."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from . import cdp, osutil
from .component import Component
from .results import Failure

logger = logging.getLogger(__name__)

WINDOW = {"url": "about:blank", "newWindow": True, "background": True, "width": 1280, "height": 900}
MAX_SOCKET_PATH = 103
ACTION_TIMEOUT_MS = 10_000
DELETE_SECONDS = 5


class SuiteError(Exception):
    """agent-browser refused or failed one command."""

    def __init__(self, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.data = data if isinstance(data, dict) else {}


def _free_port() -> int:
    # Port 0 would make Chrome choose, and then it reports navigator.webdriver as true.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _port_open(port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


class Browser:
    def __init__(self, data_dir: Path, component: Component, *, browser_path: str = "",
                 home: Path | None = None) -> None:
        self.component = component
        self.lock = asyncio.Lock()
        self.starting = False
        self.error = ""
        self.tab: dict[str, str] | None = None
        self.panel_port = 0
        self.profile = data_dir / "profile"
        self.screenshots = data_dir / "screenshots"
        self._browser_path = browser_path
        self._data_dir = data_dir
        self._record_file = data_dir / "browser.json"
        self._relay_file = data_dir / "relay.json"
        self._sockets = (home or Path.home()) / ".df-browser" / hashlib.sha256(str(data_dir).encode()).hexdigest()[:8]
        self._chrome: dict[str, Any] | None = None  # pid, port, endpoint
        self._relay_pid = 0
        self._refreshed = 0.0
        self._http = httpx.AsyncClient(trust_env=False, timeout=2)

    # ── agent-browser ──────────────────────────────

    def _environment(self) -> dict[str, str]:
        """The user's own agent-browser settings and proxies stay out of this one."""
        inherited = {key: value for key, value in os.environ.items()
                     if not key.upper().startswith("AGENT_BROWSER_") and not key.upper().endswith("_PROXY")}
        return inherited | {
            "AGENT_BROWSER_SESSION": "df",
            "AGENT_BROWSER_SOCKET_DIR": str(self._sockets),
            "AGENT_BROWSER_SCREENSHOT_DIR": str(self.screenshots),
            "AGENT_BROWSER_CONFIG": str(self._data_dir / "agent-browser.json"),
            "AGENT_BROWSER_DEFAULT_TIMEOUT": str(ACTION_TIMEOUT_MS),
            "AGENT_BROWSER_NO_VERSION_CHECK": "1",
            # It must never start a browser of its own; with no program to start it fails instead.
            "AGENT_BROWSER_EXECUTABLE_PATH": str(self._data_dir / "not-a-browser"),
        }

    def _run_suite(self, name: str, arguments: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            # Arguments go through stdin: they may be long, and process lists are public.
            # The answer goes to a file: on Windows the process that `connect` leaves running inherits
            # the output, and a pipe would then never reach its end.
            with tempfile.TemporaryFile() as output:
                subprocess.run(
                    [str(self.component.path), "mcp", "call", f"agent_browser_{name}", "-"],
                    input=json.dumps(arguments).encode(), stdout=output, stderr=subprocess.DEVNULL, timeout=timeout,
                    env=self._environment(), cwd=self._data_dir, start_new_session=True,
                    creationflags=osutil.CREATE_NO_WINDOW if osutil.WINDOWS else 0,
                )
                output.seek(0)
                reply = json.loads(output.read())
        except subprocess.TimeoutExpired as exc:
            raise SuiteError("timed out") from exc
        except (OSError, ValueError) as exc:
            raise SuiteError(f"agent-browser did not answer: {type(exc).__name__}") from exc
        response = (reply.get("structuredContent") or {}).get("response") or {}
        if reply.get("isError") or not response.get("success"):
            raise SuiteError(str(response.get("error") or reply.get("error") or "command failed"), response.get("data"))
        return response.get("data") or {}

    async def call(self, name: str, arguments: dict[str, Any] | None = None, *, timeout: float = 30) -> dict[str, Any]:
        return await asyncio.to_thread(self._run_suite, name, arguments or {}, timeout)

    # ── state ──────────────────────────────────────

    async def _chrome_json(self, path: str) -> Any:
        """Chrome's own debugging endpoint; None when it does not answer."""
        if self._chrome is None:
            return None
        try:
            response = await self._http.get(f"http://127.0.0.1:{self._chrome['port']}/json/{path}")
            return response.json() if path in ("version", "list") else response.text
        except (httpx.HTTPError, ValueError):
            return None

    async def pages(self) -> list[dict[str, Any]]:
        return [page for page in await self._chrome_json("list") or [] if page.get("type") == "page"]

    async def tabs(self) -> list[dict[str, Any]]:
        """Open tabs. Keeps only the current one running at full speed while it is not in front."""
        tabs = (await self.call("tab_list")).get("tabs")
        if not tabs:
            raise SuiteError("no tabs")
        titles = {page["id"]: page for page in await self.pages()}
        result = []
        for tab in tabs:
            wanted = "live" if tab["active"] else "throttled"
            if tab.get("keep") != wanted:
                await self.call("tab_keep", {"tab": tab["tabId"], "keep": wanted})
            page = titles.get(tab["targetId"], tab)
            result.append({"tab": tab["tabId"], "title": str(page["title"])[:100], "url": str(page["url"])[:500],
                           "active": tab["active"], "target": tab["targetId"]})
        self.tab = next((tab for tab in result if tab["active"]), None)
        self._refreshed = time.monotonic()
        return result

    async def refresh(self) -> list[dict[str, Any]]:
        """Tabs of a running browser, reconnecting when agent-browser, its panel or the relay has gone."""
        try:
            tabs = await self.tabs()
            if await _port_open(self.panel_port):
                return tabs
        except SuiteError:
            pass
        await self._connect()
        return await self.tabs()

    async def status(self) -> dict[str, Any]:
        """State for the page. Never starts anything, and never waits for a running tool."""
        state, message = "stopped", "浏览器已关闭。" if self._chrome else "浏览器还没有启动。"
        if self.component.asset is None:
            state, message = "unsupported", "浏览器插件目前只支持 macOS 和 64 位 Windows。"
        elif self.component.downloading:
            state, message = "downloading", "正在下载浏览器组件。"
        elif not self.component.ready():
            state, message = "not_downloaded", self.component.error or "需要先下载浏览器组件。"
        elif self.starting:
            state, message = "starting", "正在启动浏览器。"
        elif await self.pages():
            state, message = "running", ""
            if not self.lock.locked() and time.monotonic() - self._refreshed > 3:
                async with self.lock:
                    try:
                        await self.refresh()
                    except (SuiteError, Failure, OSError, subprocess.SubprocessError):
                        logger.warning("浏览器组件连接失败", exc_info=True)
                        state, message = "error", "浏览器组件连接失败"  # The next status tries again.
        elif not osutil.find_browser(self._browser_path):
            state, message = "no_browser", "没有找到 Chrome。请先安装 Chrome，或在插件设置里填写浏览器程序路径。"
        elif self.error:
            state, message = "error", self.error
        running = state == "running"
        return {
            "state": state, "message": message, "download": self.component.progress(),
            "panel_url": f"http://127.0.0.1:{self.panel_port}/" if running and self.panel_port else "",
            "tab": {key: self.tab[key] for key in ("title", "url")} if running and self.tab else None,
        }

    # ── lifecycle ──────────────────────────────────

    def check(self) -> str:
        """The browser program to use, or why there is none."""
        if self.component.asset is None:
            raise Failure("platform_unsupported", "浏览器插件目前只支持 macOS 和 64 位 Windows。")
        if not self.component.ready():
            raise Failure("component_missing", "浏览器组件还没有下载，需要用户在会话右侧栏的浏览器页签里点“下载”。")
        browser = osutil.find_browser(self._browser_path)
        if browser is None:
            raise Failure("browser_missing", "没有找到 Chrome，需要用户安装 Chrome 或在插件设置里填写浏览器程序路径。")
        return browser

    async def ensure(self) -> list[dict[str, Any]]:
        """A running, connected browser. Call with the lock held."""
        try:
            if await self.pages():
                return await self.refresh()
            browser = self.check()
            self.starting, self.error = True, ""
            await self._start(browser)
            return await self.tabs()
        except Failure as exc:
            self.error = exc.message
            raise
        except Exception as exc:
            logger.warning("浏览器启动失败", exc_info=True)
            self.error = "浏览器启动失败"
            raise Failure("browser_start_failed", self.error) from exc
        finally:
            self.starting = False
            if self._chrome is not None and "endpoint" not in self._chrome:
                self._chrome = None

    async def adopt(self) -> bool:
        """Take back the browser of a previous backend. Ends it when it no longer answers."""
        record = self._read(self._record_file)
        # The relay of a backend that has just died may still be closing the browser.
        previous, marker = self._read(self._relay_file).get("pid"), str(self._relay_file)
        if previous and marker in await asyncio.to_thread(osutil.command_line, previous):
            if not await asyncio.to_thread(osutil.wait_for_exit, previous, 12):
                await asyncio.to_thread(osutil.end_process, previous, marker)
        self._relay_file.unlink(missing_ok=True)
        holder = await asyncio.to_thread(osutil.profile_holder, self.profile)
        if holder is None:
            return False
        if holder == record.get("pid"):
            self._chrome = record
            if await self._chrome_json("version"):
                return True
        self._chrome = None
        if not await asyncio.to_thread(osutil.end_process, holder, f"--user-data-dir={self.profile}"):
            raise Failure("profile_in_use", f"浏览器数据目录正被进程 {holder} 占用，需要先关闭它", pid=holder)
        return False

    async def recover(self) -> None:
        """At plugin start: reconnect to a browser left running, without opening a new one."""
        async with self.lock:
            try:
                if self._record_file.exists() and self.component.ready() and await self.adopt():
                    await self._connect()
            except (Failure, SuiteError, OSError, subprocess.SubprocessError):
                logger.warning("没有接回上次的浏览器", exc_info=True)

    async def _start(self, browser: str) -> None:
        for directory in (self.profile, self.screenshots, self._sockets):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not osutil.WINDOWS and len(str(self._sockets / "df.sock")) > MAX_SOCKET_PATH:
            raise Failure("browser_start_failed", "用户目录的路径太长，浏览器组件无法启动")
        (self._data_dir / "agent-browser.json").write_text("{}")
        await self._stop_relay()
        if not await self.adopt():
            port = _free_port()
            pid = await asyncio.to_thread(osutil.launch_browser, browser, [
                f"--user-data-dir={self.profile}", f"--remote-debugging-port={port}",
                "--disable-backgrounding-occluded-windows", "--no-first-run", "--no-default-browser-check",
                f"--window-size={WINDOW['width']},{WINDOW['height']}", "--no-startup-window",
            ])
            self._chrome = {"pid": pid, "port": port}
            deadline = time.monotonic() + 20
            while not (version := await self._chrome_json("version")):
                if time.monotonic() > deadline:
                    raise Failure("browser_start_failed", "浏览器没有在 20 秒内就绪")
                await asyncio.sleep(0.1)
            self._chrome["endpoint"] = version["webSocketDebuggerUrl"]
            self._chrome["pid"] = pid or await asyncio.to_thread(osutil.profile_holder, self.profile)
            if self._chrome["pid"] is None:
                raise Failure("browser_start_failed", "没有找到刚启动的浏览器进程")
            self._record_file.write_text(json.dumps(self._chrome))
        if not await self.pages():
            await asyncio.to_thread(cdp.command, self._chrome["endpoint"], "Target.createTarget", **WINDOW)
        await self._connect()

    async def _connect(self) -> None:
        """A fresh relay, with agent-browser attached through it and its panel being served."""
        assert self._chrome is not None
        await self._stop_relay()
        self._relay_pid = await asyncio.to_thread(osutil.spawn, [
            sys.executable, str(Path(__file__).with_name("relay.py")), str(os.getpid()), str(self._chrome["pid"]),
            self._chrome["endpoint"], str(self.component.path), str(self._relay_file),
        ], env=self._environment(), console=True)
        deadline = time.monotonic() + 20
        while not (port := self._read(self._relay_file).get("port")):
            if time.monotonic() > deadline:
                raise Failure("browser_start_failed", "浏览器的本机转发没有启动")
            await asyncio.sleep(0.05)
        await self._quiet("close")
        path = self._chrome["endpoint"].split("/", 3)[3]
        await self.call("connect", {"target": f"ws://127.0.0.1:{port}/{path}"})
        # Always a new panel, and so a new address: a page that has seen its session close, for instance through
        # the panel's own "Close all sessions", would go on showing it as closing.
        await self._quiet("dashboard_stop")
        self.panel_port = (await self.call("dashboard_start", {"port": _free_port()}))["port"]

    async def _quiet(self, name: str) -> None:
        try:
            await self.call(name, timeout=5)
        except SuiteError:
            logger.debug("agent-browser %s 失败", name, exc_info=True)

    async def _stop_relay(self) -> None:
        if self._relay_pid:
            await asyncio.to_thread(osutil.end_process, self._relay_pid, str(self._relay_file))
            self._relay_pid = 0
            self._relay_file.unlink(missing_ok=True)

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return {}

    async def focus(self) -> None:
        """Bring the real window to the front, showing the current tab."""
        pages = await self.pages()
        if not pages:
            raise Failure("browser_start_failed", "浏览器没有在运行。")
        targets = [page["id"] for page in pages]
        target = self.tab["target"] if self.tab and self.tab["target"] in targets else targets[0]
        await self._chrome_json(f"activate/{target}")
        if osutil.WINDOWS:
            await asyncio.to_thread(osutil.raise_window, self._chrome["pid"])

    async def _lock_soon(self) -> bool:
        """False when a tool is still waiting for a page; closing the browser ends it."""
        try:
            return await asyncio.wait_for(self.lock.acquire(), 3)
        except TimeoutError:
            return False

    async def stop(self) -> None:
        await self._lock_soon()
        await self._close()
        await self._http.aclose()

    async def clear(self) -> None:
        """Close the browser and delete its data. The downloaded component stays."""
        if not await self._lock_soon():
            await self._close()
            await self.lock.acquire()  # Nothing may start a browser while its data is being deleted.
        try:
            await self._close()
            if holder := await asyncio.to_thread(osutil.profile_holder, self.profile):
                raise Failure("profile_in_use", f"浏览器数据目录仍被进程 {holder} 占用，数据没有清除", pid=holder)
            await asyncio.to_thread(self._delete_data)
            self.error = ""
        finally:
            self.lock.release()

    def _delete_data(self) -> None:
        """Only these two directories, and never through a link: rmtree refuses one.

        Chrome's helper processes may write for a moment after the main one is gone, and on Windows a file
        that is still open cannot be deleted, so this tries for a few seconds.
        """
        deadline = time.monotonic() + DELETE_SECONDS
        for directory in (self.profile, self.screenshots):
            while os.path.lexists(directory):
                try:
                    shutil.rmtree(directory)
                except OSError as exc:
                    if time.monotonic() > deadline:
                        logger.warning("浏览器数据没有清除干净", exc_info=True)
                        raise Failure("action_failed", "有文件不能删除，浏览器数据没有清除干净") from exc
                    time.sleep(0.2)

    async def _close(self) -> None:
        """Detach agent-browser first, then close Chrome so that it saves its data."""
        if self._chrome is not None:
            await self._quiet("dashboard_stop")
            await self._quiet("close")
            pid, endpoint = self._chrome.get("pid"), self._chrome.get("endpoint")
            try:
                if endpoint:
                    await asyncio.to_thread(cdp.command, endpoint, "Browser.close")
            except Exception:
                logger.debug("浏览器没有响应关闭命令", exc_info=True)
            if pid and not await asyncio.to_thread(osutil.wait_for_exit, pid, 8):
                await asyncio.to_thread(osutil.end_process, pid, f"--user-data-dir={self.profile}")
            self._chrome, self.tab, self.panel_port = None, None, 0
            self._record_file.unlink(missing_ok=True)
        # A start that was cut short may have left processes that nothing here knows yet.
        self._relay_pid = self._relay_pid or self._read(self._relay_file).get("pid", 0)
        await self._stop_relay()
        if holder := await asyncio.to_thread(osutil.profile_holder, self.profile):
            await asyncio.to_thread(osutil.end_process, holder, f"--user-data-dir={self.profile}")
