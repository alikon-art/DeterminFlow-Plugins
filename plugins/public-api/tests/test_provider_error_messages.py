"""Error messages registered with the Core Provider for each identity."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from determinflow_plugin_public_api.backend.provider import CoreProviderGateway

from test_service import (
    FakeBrowserAuthorization,
    build_service,
    credential_response,
)

NOW = datetime(2026, 8, 8, 8, tzinfo=UTC)
PROVIDER_ID = "determinflow-public"
CATEGORY_MESSAGES = {
    "quota_exhausted": "公益模型额度已用完，请稍后再试",
    "rate_limited": "公益模型请求过于频繁，请稍后再试",
    "authentication_failed": "公益模型凭据已失效，请在账户菜单里点“刷新额度”后重新发送。",
    "service_unavailable": "公益模型暂时不可用，请稍后再试",
    "unknown": "公益模型调用失败，请稍后再试",
}
ANONYMOUS_MESSAGES = {
    "insufficient_user_quota": (
        "公益模型的公共额度暂时用完了，请稍后再试。"
        "登录笔枢账号后可使用账号自己的免费额度。"
    ),
    "pre_consume_token_quota_failed": (
        "今日或本周的免费额度已用完，额度恢复后可继续使用。登录笔枢账号后额度更高。"
    ),
}
RESTRICTED_MESSAGES = {
    "insufficient_user_quota": "公益模型的公共额度暂时用完了，请稍后再试。",
    "pre_consume_token_quota_failed": (
        "今日或本周的免费额度已用完，额度恢复后可继续使用。"
    ),
}
SIGNED_IN_MESSAGES = {
    "insufficient_user_quota": (
        "今日或本周的免费额度已用完，充值余额也不足。额度恢复或充值后可继续使用。"
    ),
    "pre_consume_token_quota_failed": (
        "今日或本周的免费额度已用完，额度恢复后可继续使用。"
    ),
}


class CoreDouble:
    """The Provider HTTP contract, merging updates by top-level key like Core."""

    def __init__(
        self,
        *,
        drops_unknown_fields: bool = False,
        rejects_unknown_categories: bool = False,
        rejects_writes: bool = False,
    ) -> None:
        self.app = FastAPI()
        self.providers: dict[str, dict[str, Any]] = {}
        self.writes: list[tuple[str, dict[str, Any]]] = []

        def accept(method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
            self.writes.append((method, dict(payload)))
            if rejects_writes:
                return None
            if rejects_unknown_categories and not (
                set(payload["error_messages"]) <= set(CATEGORY_MESSAGES)
            ):
                return None
            if drops_unknown_fields:
                payload.pop("upstream_error_messages", None)
            return payload

        @self.app.get("/api/model-providers")
        async def list_providers():
            return {"providers": self.providers}

        @self.app.post("/api/model-providers")
        async def add_provider(request: Request):
            payload = accept("POST", await request.json())
            if payload is None:
                return JSONResponse({"detail": "rejected"}, status_code=400)
            self.providers[payload.pop("provider_id")] = payload
            return {"success": True}

        @self.app.put("/api/model-providers/{provider_id}")
        async def update_provider(provider_id: str, request: Request):
            payload = accept("PUT", await request.json())
            if payload is None:
                return JSONResponse({"detail": "rejected"}, status_code=400)
            self.providers[provider_id].update(payload)
            return {"success": True}

        @self.app.put("/api/model-providers/{provider_id}/priority")
        async def prioritize_provider(provider_id: str):
            return {"success": True}

        @self.app.delete("/api/model-providers/{provider_id}")
        async def delete_provider(provider_id: str):
            self.providers.pop(provider_id, None)
            return {"success": True}

    @property
    def provider(self) -> dict[str, Any]:
        return self.providers[PROVIDER_ID]


def issue_by_authorization(request: httpx.Request) -> httpx.Response:
    signed_in = bool(request.headers.get("authorization"))
    return httpx.Response(
        200,
        json=credential_response(
            NOW,
            access_tier="authenticated" if signed_in else "anonymous",
        ),
    )


def service_on(
    tmp_path: Path,
    core: CoreDouble,
    handler: Any = issue_by_authorization,
    account: FakeBrowserAuthorization | None = None,
):
    service, _providers = build_service(
        tmp_path,
        handler,
        clock=lambda: NOW,
        browser_auth=account or FakeBrowserAuthorization(),
    )
    service.providers = CoreProviderGateway(core.app, owner="public-api")
    return service


@pytest.mark.parametrize(
    ("signed_in", "access_tier", "expected"),
    [
        (False, "anonymous", ANONYMOUS_MESSAGES),
        (False, "restricted", RESTRICTED_MESSAGES),
        (True, "authenticated", SIGNED_IN_MESSAGES),
        (True, "restricted", SIGNED_IN_MESSAGES),
    ],
)
def test_registered_messages_follow_the_identity(
    tmp_path: Path,
    signed_in: bool,
    access_tier: str,
    expected: dict[str, str],
) -> None:
    async def scenario() -> None:
        core = CoreDouble()

        def handler(request: httpx.Request) -> httpx.Response:
            assert bool(request.headers.get("authorization")) is signed_in
            return httpx.Response(
                200, json=credential_response(NOW, access_tier=access_tier)
            )

        service = service_on(tmp_path, core, handler)
        if signed_in:
            await service.login_account()
        else:
            await service.ensure_credential()

        assert service.status().last_error is None
        assert core.provider["error_messages"] == CATEGORY_MESSAGES
        assert core.provider["upstream_error_messages"] == expected

    asyncio.run(scenario())


def test_unknown_signed_out_tier_uses_the_restricted_messages() -> None:
    async def scenario() -> None:
        core = CoreDouble()
        await CoreProviderGateway(core.app, owner="public-api").apply(
            {
                "provider_id": PROVIDER_ID,
                "base_url": "https://relay.example.test/v1",
                "api_key": "public-key",
                "models": ["public-model"],
                "models_config": {},
                "access_tier": "future-tier",
                "authenticated": False,
            }
        )

        assert core.provider["upstream_error_messages"] == RESTRICTED_MESSAGES

    asyncio.run(scenario())


def test_login_and_logout_replace_the_registered_messages(tmp_path: Path) -> None:
    async def scenario() -> None:
        core = CoreDouble()
        service = service_on(tmp_path, core)

        await service.ensure_credential()
        assert core.provider["upstream_error_messages"] == ANONYMOUS_MESSAGES
        await service.login_account()
        assert core.provider["upstream_error_messages"] == SIGNED_IN_MESSAGES
        await service.logout_account()
        assert core.provider["upstream_error_messages"] == ANONYMOUS_MESSAGES

    asyncio.run(scenario())


def test_failed_token_refresh_registers_the_signed_out_messages(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        core = CoreDouble()
        expired = False

        class ExpiringAccount(FakeBrowserAuthorization):
            async def refresh_access_token(self, _stale_access_token: str) -> None:
                self.current_tokens = None
                return None

        def handler(request: httpx.Request) -> httpx.Response:
            if expired and request.headers.get("authorization"):
                return httpx.Response(401, json={"detail": "expired"})
            return issue_by_authorization(request)

        service = service_on(tmp_path, core, handler, ExpiringAccount())
        await service.login_account()
        assert core.provider["upstream_error_messages"] == SIGNED_IN_MESSAGES

        expired = True
        status = await service.ensure_credential(force=True)

        assert status.signed_in is False
        assert core.writes[-1][0] == "PUT"
        assert core.provider["upstream_error_messages"] == ANONYMOUS_MESSAGES

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "core_options",
    [
        {"drops_unknown_fields": True},
        {"drops_unknown_fields": True, "rejects_unknown_categories": True},
    ],
    ids=["drops-unknown-fields", "accepts-only-five-categories"],
)
def test_older_core_still_accepts_the_provider(
    tmp_path: Path,
    core_options: dict[str, bool],
) -> None:
    async def scenario() -> None:
        core = CoreDouble(**core_options)
        service = service_on(tmp_path, core)

        await service.ensure_credential()
        status = await service.ensure_credential(force=True)

        assert status.state == "active"
        assert status.last_error is None
        assert [method for method, _ in core.writes] == ["POST", "PUT"]
        assert all(
            payload["upstream_error_messages"] == ANONYMOUS_MESSAGES
            for _, payload in core.writes
        )
        assert core.provider["error_messages"] == CATEGORY_MESSAGES
        assert "upstream_error_messages" not in core.provider

    asyncio.run(scenario())


def test_rejected_provider_write_tells_the_user_what_to_do(tmp_path: Path) -> None:
    async def scenario() -> None:
        service = service_on(tmp_path, CoreDouble(rejects_writes=True))

        status = await service.ensure_credential()

        assert status.last_error == "公益模型凭据写入失败，请重启应用后重试。"

    asyncio.run(scenario())
