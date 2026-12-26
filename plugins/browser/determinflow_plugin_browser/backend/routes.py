"""Local HTTP interface for the plugin page."""

from __future__ import annotations

import ipaddress
from collections.abc import Callable
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .results import Failure

if TYPE_CHECKING:
    from .extension import BrowserService


class SessionBody(BaseModel):
    session: str | None = Field(default=None, max_length=128)


class StartBody(SessionBody):
    take_over: bool = False


class PresenceBody(SessionBody):
    visible: bool


class InputBody(SessionBody):
    text: str


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def require_local_page(request: Request) -> None:
    """This computer only, and never another website: same rule as Core's local-only routes, but a
    page on another local port counts as another website too."""
    origin = request.headers.get("origin")
    listed = getattr(request.app.state, "cors_origins", ())
    same_page = origin is None or urlsplit(origin).netloc == request.headers.get("host") or (
        "*" not in listed and origin in listed)
    if not (request.client and _loopback(request.client.host) and _loopback(request.url.hostname) and same_page):
        raise HTTPException(status_code=403, detail="只能在运行 DeterminFlow 的电脑上使用浏览器。")


def build_router(get_service: Callable[[], BrowserService]) -> APIRouter:
    router = APIRouter(prefix="/api/plugins/browser", tags=["browser-plugin"],
                       dependencies=[Depends(require_local_page)])

    @router.get("/status")
    async def status(session: str | None = Query(default=None, max_length=128)) -> dict:
        return await get_service().status(session)

    @router.post("/download")
    async def download() -> dict:
        return await get_service().download()

    @router.post("/start")
    async def start(body: StartBody) -> dict:
        return await _expected(get_service().begin(body.session, body.take_over))

    @router.post("/presence")
    async def presence(body: PresenceBody) -> dict:
        return await get_service().presence(body.session, body.visible)

    @router.post("/release")
    async def release() -> dict:
        return await get_service().release()

    @router.post("/focus")
    async def focus() -> dict:
        return await _expected(get_service().focus())

    @router.post("/input")
    async def send_input(body: InputBody) -> dict:
        return await _expected(get_service().input(body.session, body.text))

    @router.post("/clear")
    async def clear(body: SessionBody) -> dict:
        return await _expected(get_service().clear(body.session))

    return router


async def _expected(call) -> dict:
    try:
        return await call
    except Failure as exc:
        raise HTTPException(status_code=409, detail={"reason": exc.reason, "message": exc.message}) from exc
