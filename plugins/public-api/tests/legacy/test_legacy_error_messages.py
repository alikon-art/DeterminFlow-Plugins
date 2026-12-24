"""Error messages on the path used by Core clients without an account service."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from determinflow_plugin_public_api.backend.provider import ProviderRequestError

from test_legacy_service import (
    FakeBrowserAuthorization,
    build_service,
    credential_response,
)

NOW = datetime(2026, 8, 8, 8, tzinfo=UTC)


class RecordingGateway:
    """Record the identity each Provider write is made for."""

    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.identities: list[tuple[bool, str]] = []

    async def is_usable(self, _provider_id: str) -> bool:
        return True

    async def apply(self, credential: dict[str, Any]) -> None:
        if self.fails:
            raise ProviderRequestError("rejected")
        self.identities.append(
            (credential["authenticated"], credential["access_tier"])
        )

    async def remove(self, _provider_id: str) -> None:
        return None


def issue_by_authorization(request: httpx.Request) -> httpx.Response:
    signed_in = bool(request.headers.get("authorization"))
    return httpx.Response(
        200,
        json=credential_response(
            NOW,
            access_tier="authenticated" if signed_in else "anonymous",
        ),
    )


async def login(service: Any) -> None:
    await service.start_login()
    assert service._login_task is not None
    await service._login_task


def test_provider_writes_carry_the_current_identity(tmp_path: Path) -> None:
    async def scenario() -> None:
        session_expired = False

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/desktop-auth/logout":
                return httpx.Response(200, json={})
            if request.url.path == "/api/desktop-auth/refresh":
                return httpx.Response(401, json={"detail": "invalid"})
            if session_expired and request.headers.get("authorization"):
                return httpx.Response(401, json={"detail": "expired"})
            return issue_by_authorization(request)

        service, _providers = build_service(
            tmp_path,
            handler,
            clock=lambda: NOW,
            browser_auth=FakeBrowserAuthorization(),
        )
        gateway = RecordingGateway()
        service.providers = gateway

        await service.ensure_credential()
        await login(service)
        await service.logout()
        await login(service)
        session_expired = True
        await service.ensure_credential(force=True)

        assert gateway.identities == [
            (False, "anonymous"),
            (True, "authenticated"),
            (False, "anonymous"),
            (True, "authenticated"),
            (False, "anonymous"),
        ]

    asyncio.run(scenario())


def test_unauthorized_response_with_another_code_still_refreshes_the_session(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        requests: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            authorization = request.headers.get("authorization")
            requests.append((request.url.path, authorization))
            if request.url.path == "/api/desktop-auth/refresh":
                return httpx.Response(
                    200,
                    json={"access_token": "access-new", "refresh_token": "refresh-new"},
                )
            if authorization == "Bearer access-old":
                return httpx.Response(
                    401,
                    json={"detail": {"code": "installation_mismatch", "message": ""}},
                )
            return issue_by_authorization(request)

        service, _providers = build_service(
            tmp_path,
            handler,
            clock=lambda: NOW,
            browser_auth=FakeBrowserAuthorization(),
        )
        await login(service)

        assert service.status().signed_in is True
        assert service.status().last_error is None
        assert requests == [
            ("/api/public-api/credentials", "Bearer access-old"),
            ("/api/desktop-auth/refresh", None),
            ("/api/public-api/credentials", "Bearer access-new"),
        ]

    asyncio.run(scenario())


def test_rejected_provider_write_tells_the_user_what_to_do(tmp_path: Path) -> None:
    async def scenario() -> None:
        service, _providers = build_service(
            tmp_path, issue_by_authorization, clock=lambda: NOW
        )
        service.providers = RecordingGateway(fails=True)

        status = await service.ensure_credential()

        assert status.last_error == "公益模型凭据写入失败，请重启应用后重试。"

    asyncio.run(scenario())
