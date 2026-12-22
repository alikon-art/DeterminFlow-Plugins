"""Translate Cursor ACP updates into DeterminFlow events and projections."""
from __future__ import annotations

import json
from typing import Any

from src.extension_api import SessionRuntimeHost

_TERMINAL = {"completed", "failed", "cancelled", "disconnected"}
_SUBAGENT_UPDATES = {"subagent_spawned", "subagent_state_update"}
_TOKEN_KEYS = {
    "inputTokens": "prompt_tokens", "outputTokens": "completion_tokens",
    "totalTokens": "total_tokens", "reasoningTokens": "reasoning_tokens",
    "cachedReadTokens": "cached_tokens",
}


def usage_tokens(payload: dict[str, Any]) -> dict[str, int]:
    return {
        key: count for vendor, key in _TOKEN_KEYS.items()
        if type(count := payload.get(vendor)) is int and count >= 0
    }


def _tool_output(tool: dict[str, Any]) -> str:
    text = "\n".join(
        item["content"]["text"] for item in tool.get("content") or []
        if item.get("type") == "content" and item.get("content", {}).get("type") == "text"
    )
    if text:
        return text
    raw = tool.get("rawOutput")
    if raw is None:
        return ""
    return raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)


def _tool_fields(tool: dict[str, Any], bridge_name: str) -> tuple[str, Any]:
    args = tool.get("rawInput") or {}
    title = tool.get("title") or tool.get("kind") or "tool"
    if not isinstance(args, dict):
        return title, args
    identifier = args.get("providerIdentifier")
    name = args.get("toolName")
    if isinstance(identifier, str) and isinstance(name, str):
        provider = identifier.split("::mcpScope:", 1)[0]
        if provider == bridge_name:
            return name.removeprefix("mcp__").removeprefix(f"{bridge_name}__"), args.get("args") or {}
        return f"{provider}: {name}", args.get("args") or {}
    for prefix in (f"{bridge_name}: ", f"mcp__{bridge_name}__", f"{bridge_name}__"):
        if title.startswith(prefix):
            return title.removeprefix(prefix), args
    if args.get("_toolName") == "task" or title.startswith("Task: "):
        task = args.get("prompt") or args.get("description") or title.removeprefix("Task: ")
        return "cursor_subagent", {"task": task}
    return args.get("_toolName") or title, args


class CursorTurn:
    def __init__(self, host: SessionRuntimeHost, bridge_name: str) -> None:
        self.host = host
        self.bridge_name = bridge_name
        self.text: list[str] = []
        self.tokens: dict[str, int] = {}
        self.prompt_pending = False
        self.interrupt_requested = False
        self.interrupt_sent = False
        self._chunks: dict[str, list[str]] = {}
        self._tools: dict[str, dict[str, Any]] = {}
        self._started: dict[str, str] = {}
        self._finished: set[str] = set()
        self._subagents: dict[str, str] = {}
        self._provider_turn_id: str | None = None

    async def remember_id(self, payload: dict[str, Any]) -> None:
        turn_id = payload.get("turnId") or (payload.get("_meta") or {}).get("turnId")
        if isinstance(turn_id, str) and turn_id and self._provider_turn_id is None:
            self._provider_turn_id = turn_id
            await self.host.remember_provider_turn_id(turn_id)

    async def _flush_text(self) -> None:
        if not self._chunks:
            return
        message = {"type": "assistant", "content": "".join(self._chunks.get("token", []))}
        if "reasoning_token" in self._chunks:
            message["reasoning_content"] = "".join(self._chunks["reasoning_token"])
        await self.host.append_projection(message)
        self._chunks.clear()

    async def accept(self, params: dict[str, Any], session_id: str) -> None:
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        parent = params.get("sessionId")
        if kind in _SUBAGENT_UPDATES:
            if parent == session_id or parent in self._subagents:
                await self._subagent(update)
            return
        if parent != session_id:
            return
        await self.remember_id(update)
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
            await self._tool(update)
        elif kind == "usage_update":
            self.tokens.update(usage_tokens(update.get("usage") or update))

    async def _start(self, call_id: str, name: str, args: Any) -> None:
        if call_id in self._started:
            return
        await self._flush_text()
        await self.host.emit({"type": "tool_start", "name": name, "args": args, "run_id": call_id})
        await self.host.append_projection({
            "type": "assistant", "content": "", "tool_calls": [{"id": call_id, "name": name, "args": args}],
        })
        self._started[call_id] = name

    async def _end(self, call_id: str, status: str, result: str) -> None:
        name = self._started.pop(call_id)
        self._finished.add(call_id)
        self._tools.pop(call_id, None)
        status = "completed" if status == "completed" else "failed"
        await self.host.emit({
            "type": "tool_end", "name": name, "run_id": call_id, "status": status, "result": result[:2000],
        })
        await self.host.append_projection({
            "type": "tool", "content": result, "name": name, "tool_call_id": call_id, "tool_status": status,
        })

    async def _tool(self, update: dict[str, Any]) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or call_id in self._finished:
            return
        tool = self._tools.setdefault(call_id, {})
        tool.update(update)
        name, args = _tool_fields(tool, self.bridge_name)
        status = tool.get("status")
        if status in (None, "pending"):
            return
        if name == "cursor_subagent":
            # The parent Task call can finish at spawn; the child state owns completion.
            # Keep the card as a fallback if no structured child update arrives.
            return
        if call_id in self._subagents.values():
            return
        await self._start(call_id, name, args)
        if status in _TERMINAL:
            raw = tool.get("rawOutput")
            if isinstance(raw, dict) and any(
                raw.get(key) for key in ("error", "rejected", "permissionDenied", "exitCode")
            ):
                status = "failed"
            await self._end(call_id, status, _tool_output(tool))

    async def _subagent(self, update: dict[str, Any]) -> None:
        child_id = update.get("subagentSessionId")
        if not isinstance(child_id, str) or not child_id:
            return
        if update.get("sessionUpdate") == "subagent_spawned":
            if child_id in self._subagents:
                return
            meta = (update.get("_meta") or {}).get("cursor") or {}
            call_id = meta.get("toolCallId")
            if not isinstance(call_id, str) or call_id in self._finished:
                call_id = f"cursor:{child_id}"
            self._subagents[child_id] = call_id
            args = {"task": update.get("task") or update.get("name") or "Cursor 子代理"}
            if update.get("name"):
                args["name"] = update["name"]
            await self._start(call_id, "cursor_subagent", args)
        else:
            call_id = self._subagents.get(child_id)
            state = update.get("state")
            if call_id in self._started and state in _TERMINAL:
                await self._end(call_id, state, state)

    async def finish(self, incomplete: str = "Cursor 未报告工具结束") -> None:
        await self._flush_text()
        for call_id, tool in list(self._tools.items()):
            if call_id not in self._subagents.values():
                name, args = _tool_fields(tool, self.bridge_name)
                if name == "cursor_subagent":
                    status = tool.get("status")
                    raw = tool.get("rawOutput")
                    ended = status in _TERMINAL and not (isinstance(raw, dict) and raw.get("isBackground"))
                    await self._start(call_id, name, args)
                    await self._end(call_id, status if ended else "failed", _tool_output(tool) if ended else incomplete)
        for call_id in list(self._started):
            await self._end(call_id, "failed", incomplete)
