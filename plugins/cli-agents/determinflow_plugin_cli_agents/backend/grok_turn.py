"""Translate Grok ACP turn events into the session host's projection."""
from __future__ import annotations

from typing import Any

from src.extension_api import CliProviderError, CliQuotaExhausted, CliRuntimeError, SessionRuntimeHost

from .tool_output import acp_content_text, drop_image_notes, raw_output_text

_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
_TOKEN_KEYS = {
    "inputTokens": "prompt_tokens", "outputTokens": "completion_tokens",
    "totalTokens": "total_tokens", "reasoningTokens": "reasoning_tokens",
    "cachedReadTokens": "cached_tokens",
}


def reasoning_effort(value: Any, options: list[dict[str, Any]]) -> str | None:
    desired = "xhigh" if value == "max" else value
    if desired not in _EFFORTS:
        return None
    config = next((item for item in options if item.get("id") == "reasoning_effort"), None)
    if config is None:
        return None
    available = {item["value"] for item in config.get("options") or []}
    matches = [item for item in _EFFORTS[:_EFFORTS.index(desired) + 1] if item in available]
    return matches[-1] if matches else next((item for item in _EFFORTS if item in available), None)


def usage_tokens(usage: dict[str, Any]) -> dict[str, int]:
    return {
        key: count for vendor, key in _TOKEN_KEYS.items()
        if (count := usage.get(vendor)) is not None and type(count) is int and count >= 0
    }


def grok_failure(error: dict[str, Any]) -> CliRuntimeError:
    # Match vendor metadata internally, while keeping authentication and endpoint details private.
    data = error.get("data")
    status = data.get("statusCode") if isinstance(data, dict) else None
    message = str(error.get("message", "")).lower()
    if status in (401, 403) or "authentication required" in message or "not authenticated" in message:
        return CliProviderError("Grok Build 登录失效", code="authentication_failed", status_code=status or 401)
    if "quota" in message or "usage limit" in message:
        resets_at = data.get("resetsAt") if isinstance(data, dict) else None
        return CliQuotaExhausted("Grok Build 订阅额度已用尽", resets_at=resets_at)
    if status == 429 or "rate limit" in message:
        return CliProviderError("Grok Build 请求过多", code="rate_limited", status_code=429)
    if type(status) is int and 500 <= status < 600:
        return CliProviderError("Grok Build 服务暂不可用", code="service_unavailable", status_code=status)
    return CliRuntimeError("Grok Build 无法完成本轮")


def _tool_result(update: dict[str, Any]) -> str:
    raw = update.get("rawOutput")
    if raw is None:
        return acp_content_text(update)
    if update.get("status") == "completed" and isinstance(raw, dict) and raw.get("type") == "MCP":
        output = raw.get("output")
        text = output.get("OkayOutput") if isinstance(output, dict) else None
        if isinstance(text, str):
            # Grok 1.0.62 在工具文字后补一行图片说明，留着会让图片引用无法解析。
            return drop_image_notes(text, "[image content will be provided separately]")
    return raw_output_text(raw)


class GrokTurn:
    def __init__(self, host: SessionRuntimeHost) -> None:
        self.host = host
        self.text: list[str] = []
        self._chunks: dict[str, list[str]] = {}
        self._tools: dict[str, dict[str, Any]] = {}
        self._started: dict[str, str] = {}
        self._finished: set[str] = set()
        self._id: str | None = None
        self.interrupt_requested = False
        self.prompt_pending = False
        self.interrupt_sent = False
        self.tokens: dict[str, int] = {}

    async def remember_id(self, payload: dict[str, Any]) -> None:
        turn_id = payload.get("turnId") or (payload.get("_meta") or {}).get("turnId")
        if not self._id and isinstance(turn_id, str) and turn_id:
            await self.host.remember_provider_turn_id(turn_id)
            self._id = turn_id

    async def flush(self) -> None:
        if self._chunks:
            await self.host.append_projection({
                "type": "assistant", "content": "".join(self._chunks.get("token", [])),
                **({"reasoning_content": "".join(self._chunks["reasoning_token"])}
                   if "reasoning_token" in self._chunks else {}),
            })
            self._chunks.clear()

    async def accept(self, update: dict[str, Any], bridge_name: str) -> None:
        await self.remember_id(update)
        kind = update.get("sessionUpdate")
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            content = update.get("content") or {}
            text = content.get("text")
            if content.get("type") == "text" and isinstance(text, str) and text:
                event = "token" if kind == "agent_message_chunk" else "reasoning_token"
                await self.host.emit({"type": event, "content": text})
                self._chunks.setdefault(event, []).append(text)
                if event == "token":
                    self.text.append(text)
        elif kind in ("tool_call", "tool_call_update"):
            await self._tool(update, bridge_name)
        elif kind == "usage_update":
            self.tokens.update(usage_tokens(update.get("usage") or update))

    async def _tool(self, update: dict[str, Any], bridge_name: str) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or call_id in self._finished:
            return
        tool = self._tools.setdefault(call_id, {})
        tool.update(update)
        args = tool.get("rawInput") or {}
        meta = tool.get("_meta") or {}
        name = meta.get("toolName") or tool.get("toolName") or tool.get("title") or "tool"
        if isinstance(args, dict):
            target = args.get("tool_name")
            if isinstance(target, str) and target.startswith(f"{bridge_name}__"):
                name = target
                args = args.get("tool_input") or {}
        name = name.removeprefix(f"{bridge_name}__")
        status = tool.get("status")
        if call_id not in self._started:
            if status == "pending" and not args:
                return
            await self.flush()
            await self.host.emit({"type": "tool_start", "name": name, "args": args, "run_id": call_id})
            await self.host.append_projection({
                "type": "assistant", "content": "", "tool_calls": [{"id": call_id, "name": name, "args": args}],
            })
            self._started[call_id] = name
        if status in ("completed", "failed"):
            name = self._started.pop(call_id)
            result = _tool_result(tool)
            await self.host.emit({
                "type": "tool_end", "name": name, "run_id": call_id, "status": status, "result": result[:2000],
            })
            await self.host.append_projection({
                "type": "tool", "content": result, "name": name, "tool_call_id": call_id, "tool_status": status,
            })
            self._tools.pop(call_id, None)
            self._finished.add(call_id)
