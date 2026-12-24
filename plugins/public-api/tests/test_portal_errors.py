"""How Portal failures map to user-facing messages."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from determinflow_plugin_public_api.backend.portal import (
    PortalRequestError,
    PublicApiPortalClient,
)

VERIFICATION = (
    "verification_required",
    "当前网络或设备需要额外验证，暂时无法领取公益额度，请稍后再试。",
)
DENIED = ("request_denied", "当前无法提供公益模型额度。")
MISMATCH = ("installation_mismatch", "登录状态与本机不匹配，请退出登录后重新登录。")
UNAUTHENTICATED = ("authentication_failed", "笔枢登录状态已失效")
FAILED = ("request_failed", "公益模型请求失败")
LIMITED = ("rate_limited", "公益模型请求过于频繁，请稍后重试")
UNAVAILABLE = ("service_unavailable", "公益模型服务暂不可用")


def coded(code: Any) -> dict[str, Any]:
    return {"json": {"detail": {"code": code, "message": "portal text"}}}


@pytest.mark.parametrize(
    ("status_code", "body", "expected"),
    [
        pytest.param(403, coded("verification_required"), VERIFICATION, id="verify"),
        pytest.param(429, coded("request_denied"), DENIED, id="denied"),
        pytest.param(403, coded("installation_mismatch"), MISMATCH, id="mismatch"),
        pytest.param(401, {"json": {"detail": "expired"}}, UNAUTHENTICATED, id="401"),
        pytest.param(
            401, coded("installation_mismatch"), UNAUTHENTICATED, id="401-other-code"
        ),
        pytest.param(403, coded("something_new"), FAILED, id="403-unknown-code"),
        pytest.param(403, coded(["request_denied"]), FAILED, id="403-malformed-code"),
        pytest.param(
            403, {"json": {"detail": "登录会话缺少公益模型权限"}}, FAILED, id="403-text"
        ),
        pytest.param(403, {"text": "<html>denied</html>"}, FAILED, id="403-not-json"),
        pytest.param(403, {"json": ["denied"]}, FAILED, id="403-not-an-object"),
        pytest.param(429, coded("something_new"), LIMITED, id="429-unknown-code"),
        pytest.param(429, {"json": {"detail": "too many"}}, LIMITED, id="429-text"),
        pytest.param(404, {"json": {"detail": "missing"}}, UNAVAILABLE, id="404"),
        pytest.param(503, {"text": "unavailable"}, UNAVAILABLE, id="503"),
        pytest.param(400, {"json": {"detail": "bad"}}, FAILED, id="400"),
        pytest.param(500, {"text": "broken"}, FAILED, id="500"),
    ],
)
def test_portal_failure_message(
    status_code: int,
    body: dict[str, Any],
    expected: tuple[str, str],
) -> None:
    portal = PublicApiPortalClient(
        "https://portal.example.test",
        app_version="0.1.0",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(status_code, **body)
        ),
    )

    with pytest.raises(PortalRequestError) as error:
        asyncio.run(portal.issue({}, access_token=None))

    assert (error.value.code, error.value.message) == expected
