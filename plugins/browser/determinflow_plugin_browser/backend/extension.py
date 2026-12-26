"""Browser plugin entrypoint."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from functools import partial
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from src.extension_api import ExtensionManifest

from .browser import Browser, SuiteError
from .component import Component
from .lease import NEW_CONVERSATION, Lease, Sessions
from .results import Failure
from .routes import build_router
from .tools import BrowserTools, register_tools

MAX_INPUT = 10_000


class BrowserService:
    """What the page and the tools share."""

    def __init__(self, data_dir: Path, session_manager: Any, *, browser_path: str = "") -> None:
        self.sessions = Sessions(session_manager)
        self.lease = Lease(self.sessions)
        self.component = Component(data_dir / "bin")
        self.browser = Browser(data_dir, self.component, browser_path=browser_path)
        self.tools = BrowserTools(self.browser, self.lease, self.sessions)
        self._tasks: set[asyncio.Task] = set()

    def background(self, work: Coroutine) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _root(self, session: str | None) -> str:
        return self.sessions.root(session)[0] if session else NEW_CONVERSATION

    def _owner(self, root: str) -> dict | None:
        """Who uses the browser, as seen by the page of one session tree."""
        owner = self.lease.describe()
        return owner and {**owner, "mine": owner["session_id"] == root}

    async def status(self, session: str | None = None) -> dict:
        root = self._root(session)
        return {**await self.browser.status(), "owner": self._owner(root),
                "released": self.lease.released(root)}

    async def download(self) -> dict:
        if not self.component.downloading:
            self.background(self.component.download())
            await asyncio.sleep(0)
        return await self.status()

    async def begin(self, session: str | None, take_over: bool = False) -> dict:
        """Start in the background; the page follows the progress through the status."""
        self.browser.check()
        self.lease.use(self._root(session), take_over=take_over)
        if not self.browser.starting and not await self.browser.pages():
            self.browser.starting = True
            self.background(self._start())
        return await self.status(session)

    async def _start(self) -> None:
        try:
            async with self.browser.lock:
                await self.browser.ensure()
        except Failure:
            pass  # Shown by the status.

    async def presence(self, session: str | None, visible: bool) -> dict:
        root = self._root(session)
        # A new conversation's browser may still be starting when its session gets an id.
        if visible and (self.lease.owner == NEW_CONVERSATION or await self.browser.pages()):
            self.lease.visible(root)
        return {"owner": self._owner(root)}

    async def release(self) -> dict:
        self.lease.release()
        return await self.status()

    async def focus(self) -> dict:
        await self.browser.focus()
        return await self.status()

    async def input(self, session: str | None, text: str) -> dict:
        """Text for the focused field of the current tab, or Enter when empty.

        It may be a password: it goes to the component through stdin, and neither the component's error
        nor the text is passed on or logged.
        """
        root = self._root(session)
        self.lease.use(root)
        if len(text) > MAX_INPUT:
            raise Failure("argument_invalid", f"一次最多输入 {MAX_INPUT} 个字")
        async with self.browser.lock:
            self.lease.use(root)
            if not await self.browser.pages():
                raise Failure("action_failed", "浏览器没有在运行")
            try:
                if text:
                    await self.browser.call("keyboard_insert_text", {"text": text})
                else:
                    await self.browser.call("press", {"key": "Enter"})
            except SuiteError as exc:
                if "timed out" in str(exc).lower():
                    raise Failure("action_timeout", "网页没有回应，请先看画面里有没有生效") from None
                raise Failure("action_failed", "没有送到网页") from None
        return {"owner": self._owner(root)}

    async def clear(self, session: str | None) -> dict:
        self.lease.use(self._root(session))
        await self.browser.clear()
        return await self.status(session)

    async def stop(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.browser.stop()


class BrowserExtension:
    manifest = ExtensionManifest(extension_id="browser", name="浏览器", version="0.1.0")

    def __init__(self) -> None:
        self._service: BrowserService | None = None

    def _get_service(self) -> BrowserService:
        if self._service is None:
            raise HTTPException(status_code=503, detail="浏览器插件尚未启动")
        return self._service

    def register(self, registrar: Any) -> None:
        self.manifest = registrar.manifest
        registrar.add_router(build_router(self._get_service))
        registrar.add_tool_contributor(partial(register_tools, tools=lambda: self._get_service().tools))

    async def start(self, runtime: Any) -> None:
        config = runtime.get_service("plugin_config", {}) or {}
        data_dir = Path(runtime.get_service("plugin_data_dir"))
        data_dir.mkdir(parents=True, exist_ok=True)
        self._service = BrowserService(data_dir, runtime.session_manager,
                                       browser_path=str(config.get("BROWSER_PATH") or ""))
        self._service.background(self._service.browser.recover())

    async def stop(self) -> None:
        if self._service is not None:
            service, self._service = self._service, None
            await service.stop()


def create_extension() -> BrowserExtension:
    return BrowserExtension()
