"""Project Antigravity ACP turn events onto the DF session."""
from __future__ import annotations

from typing import Any

from src.extension_api import SessionRuntimeHost

from .cursor_turn import usage_tokens
from .tool_output import acp_content_text, drop_image_notes, raw_output_text

_TERMINAL = {"completed", "failed", "cancelled"}


def tool_name(tool: dict[str, Any], bridge_name: str) -> str:
    title = tool.get("title") or tool.get("toolName") or tool.get("kind") or "tool"
    for prefix in ("Running ", "Run ", "MCP Tool "):
        if title.startswith(prefix):
            title = title.removeprefix(prefix).removesuffix("?")
            break
    if bridge_name:
        title = title.removeprefix(f"mcp_{bridge_name}_")
    return title


def merge_tool(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    merged = {**previous, **current}
    for key in ("rawInput", "_meta"):
        old, new = previous.get(key), current.get(key)
        if isinstance(old, dict) and (new is None or isinstance(new, dict)):
            merged[key] = {**old, **(new or {})}
    old_meta = previous.get("_meta") or {}
    new_meta = current.get("_meta") or {}
    old_vendor, new_vendor = old_meta.get("antigravity"), new_meta.get("antigravity")
    if isinstance(old_vendor, dict) and isinstance(new_vendor, dict):
        vendor = {**old_vendor, **new_vendor}
        if isinstance(old_vendor.get("swarm"), dict) and isinstance(new_vendor.get("swarm"), dict):
            vendor["swarm"] = {**old_vendor["swarm"], **new_vendor["swarm"]}
        merged["_meta"]["antigravity"] = vendor
    return merged


def _output(tool: dict[str, Any]) -> str:
    value = tool.get("rawOutput")
    text = raw_output_text(value) if value is not None else acp_content_text(tool)
    if tool.get("status") == "completed":
        # Antigravity 1.6.4 把图片存到本机，并在文字后补一行路径。
        return drop_image_notes(text, "[Resource offloaded to file://")
    return text


class AntigravityTurn:
    def __init__(self, host: SessionRuntimeHost) -> None:
        self.host = host
        self.text: list[str] = []
        self.tokens: dict[str, int] = {}
        self.prompt_pending = False
        self.interrupt_requested = False
        self.interrupt_sent = False
        self._chunks: dict[str, list[str]] = {}
        self._started: dict[str, str] = {}
        self._finished: set[str] = set()
        self._id: str | None = None

    async def remember_id(self, payload: dict[str, Any]) -> None:
        turn_id = payload.get("turnId") or (payload.get("_meta") or {}).get("turnId")
        if self._id is None and isinstance(turn_id, str) and turn_id:
            self._id = turn_id
            await self.host.remember_provider_turn_id(turn_id)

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

    async def _flush(self) -> None:
        if not self._chunks:
            return
        message = {"type": "assistant", "content": "".join(self._chunks.get("token", []))}
        if "reasoning_token" in self._chunks:
            message["reasoning_content"] = "".join(self._chunks["reasoning_token"])
        await self.host.append_projection(message)
        self._chunks.clear()

    async def _tool(self, tool: dict[str, Any], bridge_name: str) -> None:
        call_id, status = tool.get("toolCallId"), tool.get("status")
        if not isinstance(call_id, str) or call_id in self._finished or status in (None, "pending"):
            return
        if call_id not in self._started:
            name = tool_name(tool, bridge_name)
            args = tool.get("rawInput") or {}
            if isinstance(args, dict):
                args = {key: value for key, value in args.items() if key != "toolSummary"}
            await self._flush()
            await self.host.emit({"type": "tool_start", "name": name, "args": args, "run_id": call_id})
            await self.host.append_projection({
                "type": "assistant", "content": "", "tool_calls": [{"id": call_id, "name": name, "args": args}],
            })
            self._started[call_id] = name
        if status in _TERMINAL:
            await self._end(call_id, "completed" if status == "completed" else "failed", _output(tool))

    async def _end(self, call_id: str, status: str, result: str) -> None:
        name = self._started.pop(call_id)
        self._finished.add(call_id)
        await self.host.emit({
            "type": "tool_end", "name": name, "run_id": call_id, "status": status, "result": result[:2000],
        })
        await self.host.append_projection({
            "type": "tool", "content": result, "name": name, "tool_call_id": call_id, "tool_status": status,
        })

    async def finish(self, incomplete: str) -> None:
        await self._flush()
        for call_id in list(self._started):
            await self._end(call_id, "failed", incomplete)
