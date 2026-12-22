"""Grok Build's ACP client callbacks."""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from .acp_rpc import AcpDisconnected as GrokDisconnected
from .acp_rpc import AcpRpc, AcpRpcError as GrokRpcError

_EXTENSION_UPDATES = frozenset({"_x.ai/session/update", "_x.ai/session_notification"})


def _permission(params: dict[str, Any]) -> dict[str, Any]:
    options = params.get("options") or []
    for kind in ("allow_once", "allow_always"):
        for option in options:
            if option.get("kind") == kind and isinstance(option.get("optionId"), str):
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    return {"outcome": {"outcome": "cancelled"}}


class GrokRpc(AcpRpc):
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        on_disconnect: Callable[[], None],
        on_update: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        async def on_notification(method: str, params: dict[str, Any]) -> None:
            # Grok 的扩展通知只取会话名称，其余沿用标准更新。
            if method == "session/update" or (
                method in _EXTENSION_UPDATES
                and (params.get("update") or {}).get("sessionUpdate") == "session_summary_generated"
            ):
                await on_update(params)

        super().__init__(process, on_disconnect, on_notification, _on_request)


def _on_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "session/request_permission":
        return {"result": _permission(params)}
    if method in ("session/elicitation", "_x.ai/mcp/elicit"):
        return {"result": {"action": "cancel"}}
    return {"error": {"code": -32601, "message": "Unsupported client method"}}
