"""The pinned agent-browser program: downloaded on the user's request, used only when its digest matches."""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import sys
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

VERSION = "0.45.1"
SOURCE = f"https://github.com/vercel-labs/agent-browser/releases/download/v{VERSION}/"
# (system, machine) -> file name, size, SHA-256
ASSETS: dict[tuple[str, str], tuple[str, int, str]] = {
    ("darwin", "arm64"): ("agent-browser-darwin-arm64", 22435504,
                          "2d066f18d715ef7e89eb5bd4026cd2a266e9532c9e1dcd07fe018bdf87183fc7"),
    ("darwin", "x86_64"): ("agent-browser-darwin-x64", 24859704,
                           "8bedfd15ffc822f171ea835272d2afb0524489ecbf1204ea4d52d8c8dcf17e7b"),
    ("win32", "amd64"): ("agent-browser-win32-x64.exe", 25354752,
                         "a90d64f8b010b0fcba570b4835ccbf8e5b6ca3b0ac9bc325ecb03fa96b19fa29"),
}


class Component:
    def __init__(self, directory: Path, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._verified = False
        self.asset = ASSETS.get((sys.platform, platform.machine().lower()))
        # agent-browser recognizes its own running processes by this plain name; renamed, it cannot stop them.
        self.path = directory / VERSION / ("agent-browser.exe" if sys.platform == "win32" else "agent-browser")
        self.downloading = False
        self.received = 0
        self.error = ""

    def ready(self) -> bool:
        if not self._verified and self.asset and self.path.is_file():
            self._verified = self._matches(self.path)
        return self._verified

    def _matches(self, path: Path) -> bool:
        assert self.asset is not None
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        return (path.stat().st_size, digest) == self.asset[1:]

    def progress(self) -> dict:
        return {"source": SOURCE + self.asset[0] if self.asset else "", "version": VERSION,
                "received": self.received, "total": self.asset[1] if self.asset else 0, "error": self.error}

    async def download(self) -> None:
        """Fetch, check and install; every failure ends up in ``error`` and can be retried."""
        if self.asset is None or self.downloading or self.ready():
            return
        self.downloading, self.received, self.error = True, 0, ""
        partial = self.path.with_suffix(".part")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            async with httpx.AsyncClient(follow_redirects=True, timeout=30, transport=self._transport) as client:
                async with client.stream("GET", SOURCE + self.asset[0]) as response:
                    response.raise_for_status()
                    with partial.open("wb") as handle:
                        async for chunk in response.aiter_bytes():
                            self.received += len(chunk)
                            if self.received > self.asset[1]:
                                break
                            handle.write(chunk)
            if self.received != self.asset[1] or not self._matches(partial):
                self.error = "下载的文件与预期不一致，没有使用"
                return
            partial.chmod(0o700)
            os.replace(partial, self.path)
            self._verified = True
        except (httpx.HTTPError, OSError):
            logger.warning("下载 agent-browser 失败", exc_info=True)
            self.error = "下载失败，请检查网络"
        finally:
            partial.unlink(missing_ok=True)
            self.downloading = False
