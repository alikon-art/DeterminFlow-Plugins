"""通过 Claude Agent SDK 驱动本机进程，并将事件转换为宿主契约。"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from src.extension_api import (
    CliProviderError,
    CliQuotaExhausted,
    CliRuntimeError,
    SessionRuntimeHost,
    SessionRuntimeStart,
    SubscriptionQuota,
)

from . import process_tree
from .claude_launch import build_agent_options, display_tool_name
from .session_title import report_title
from .tool_output import drop_images

logger = logging.getLogger(__name__)

# 短于 SDK 关闭标准输入后等待退出的 5 秒。
_WINDOWS_EXIT_TIMEOUT = 4

_RESULT_ERROR_CODES = {
    "error_max_turns": "execution_limit",
    "error_max_budget_usd": "quota_exhausted",
}


_ASSISTANT_ERROR_CODES = {
    "authentication_failed": ("authentication_failed", 401),
    "billing_error": ("quota_exhausted", 402),
    "rate_limit": ("rate_limited", 429),
    "invalid_request": ("bad_request", 400),
    "server_error": ("service_unavailable", 503),
}


def classify_cli_failure(assistant_error: str | None, api_error_status: int | None) -> tuple[str, int | None] | None:
    """把 Claude Code 报告的厂商失败映射到会话公开错误码。"""
    if api_error_status == 404:
        return "model_unavailable", 404
    if assistant_error in _ASSISTANT_ERROR_CODES:
        code, default_status = _ASSISTANT_ERROR_CODES[assistant_error]
        return code, api_error_status or default_status
    if api_error_status in {401, 403}:
        return "authentication_failed", api_error_status
    if api_error_status == 429:
        return "rate_limited", api_error_status
    if api_error_status == 400:
        return "bad_request", 400
    if api_error_status is not None and api_error_status >= 500:
        return "service_unavailable", api_error_status
    return None


@dataclass
class _TurnState:
    pending_tools: dict[str, str] = field(default_factory=dict)
    streaming_blocks: dict[int, dict[str, str]] = field(default_factory=dict)
    assistant_text: str = ""
    assistant_error: str | None = None
    result: Any = None
    rate_limit: SubscriptionQuota | None = None
    usage_calls: int = 0
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)


def tool_result_text(content: Any) -> str:
    content = drop_images(content)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                else:
                    parts.append(json.dumps(block, ensure_ascii=False, default=str))
            else:
                parts.append(str(block))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False, default=str)


class ClaudeCliSessionRuntime:
    """处理 Claude 进程和消息，所有会话状态由宿主维护。"""

    kind = "cli_claude"

    def __init__(
        self,
        host: SessionRuntimeHost,
        startup: SessionRuntimeStart,
        *,
        client_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self._host = host
        self._startup = startup
        self._append_prompt_path = host.write_private_file("append_prompt.md", host.system_prompt()["text"])
        self._external_session_id = startup.external_session_id
        self._server_name = ""
        self._client_factory = client_factory or self._default_client_factory
        self._client: Any = None
        self._exit_watch: asyncio.Task | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._client_in_turn = False
        self._client_exited = False
        self._interrupt_sent = False
        self._title_task: asyncio.Task[None] | None = None

    @staticmethod
    def _default_client_factory(options: Any) -> Any:
        from claude_agent_sdk import ClaudeSDKClient
        return ClaudeSDKClient(options)

    async def _ensure_client(self) -> Any:
        if self._client is not None:
            process = getattr(getattr(self._client, "_transport", None), "_process", None)
            if not self._client_exited and getattr(process, "returncode", None) is None:
                return self._client
            await self.close()
        elif self._exit_watch is not None:
            # 空闲退出已摘掉旧客户端，先等它清理完再为新进程签发令牌。
            await asyncio.shield(self._exit_watch)
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
        resume_id = self._external_session_id
        client = None
        try:
            bridge = self._host.bridge_launch()
            self._server_name = bridge["name"]
            options = build_agent_options(
                self._startup,
                self._host,
                bridge,
                append_prompt_path=self._append_prompt_path,
                stderr=self._on_stderr,
                resume_session_id=resume_id,
                new_session_id=None if resume_id else str(uuid.uuid4()),
            )
            client = self._client_factory(options)
            await client.connect()
        except BaseException:
            self._host.report_connected(False)
            if client is not None:
                await asyncio.shield(self._start_disconnect(client))
            raise
        self._client = client
        self._client_exited = False
        self._host.report_connected(True)
        # SDK 的公开接收接口只在消费消息时暴露断开。旁路等待 SDK 子进程
        # 退出，以便空闲期间也能报告断开，同时保留每轮原有的接收与错误处理。
        process = getattr(getattr(client, "_transport", None), "_process", None)
        if process is not None:
            self._exit_watch = asyncio.create_task(self._watch_exit(client, process))
        if not resume_id and getattr(options, "session_id", None):
            await self._remember_external_id(options.session_id)
        return client

    async def _watch_exit(self, client: Any, process: Any) -> None:
        try:
            await process.wait()
        except Exception:
            logger.debug("等待 Claude Code 进程退出失败: %s", self._startup.session_id, exc_info=True)
            return
        if self._client is client:
            self._host.report_connected(False)
            self._client_exited = True
            if not self._client_in_turn:
                self._client = None
                task = self._start_disconnect(client)
                try:
                    await asyncio.shield(task)
                finally:
                    self._exit_watch = None

    def _start_disconnect(self, client: Any) -> asyncio.Task[None]:
        previous = self._close_task

        async def _run_disconnect() -> None:
            if previous is not None:
                await asyncio.shield(previous)
            await self._disconnect_client(client)

        task = asyncio.create_task(_run_disconnect())
        self._close_task = task

        def _clear(done: asyncio.Task[None]) -> None:
            if self._close_task is done:
                self._close_task = None

        task.add_done_callback(_clear)
        return task

    async def close(self) -> None:
        """结束进程；下一轮按外部会话 ID 恢复。"""
        client, self._client = self._client, None
        self._host.report_connected(False)
        self._client_exited = False
        if self._exit_watch is not None:
            if client is None:
                await asyncio.shield(self._exit_watch)
            else:
                self._exit_watch.cancel()
                self._exit_watch = None
        if client is not None:
            task = self._start_disconnect(client)
        else:
            task = self._close_task
        if task is not None:
            await asyncio.shield(task)

    async def _request_title(self, client: Any, content: str) -> None:
        """让 Claude Code 给新会话起名并存进它自己的记录。界面模式会自动起名，SDK 模式要由宿主请求。"""
        try:
            # SDK 尚无公开方法，直接发控制请求。拿不到名称不影响对话。
            response = await client._query._send_control_request(
                {"subtype": "generate_session_title", "description": content, "persist": True}, timeout=30,
            )
            await report_title(self._host, response.get("title"))
        except Exception as error:
            logger.info("Claude Code 未能给会话 %s 起名: %s", self._startup.session_id, type(error).__name__)

    async def _end_stuck_tree(self, client: Any) -> None:
        """Windows 上 SDK 只结束 Claude Code 自身，不给它清理子进程的机会，所以赶在 SDK 之前结束整棵树。"""
        process = getattr(getattr(client, "_transport", None), "_process", None)
        if process is None:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=_WINDOWS_EXIT_TIMEOUT)
        except TimeoutError:
            process_tree.end_process_tree(process, force=True, group=False)

    async def _disconnect_client(self, client: Any) -> None:
        if self._title_task is not None:
            self._title_task.cancel()
            self._title_task = None
        watch = asyncio.create_task(self._end_stuck_tree(client)) if process_tree.WINDOWS else None
        try:
            await client.disconnect()
        except Exception:
            logger.debug("关闭 Claude Code 进程失败: %s", self._startup.session_id, exc_info=True)
        finally:
            if watch is not None:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)

    async def interrupt(self) -> None:
        if self._client is not None and not self._interrupt_sent:
            self._interrupt_sent = True
            await self._client.interrupt()

    async def run_turn(self, content: str) -> str:
        self._interrupt_sent = False
        self._client_in_turn = True
        state = _TurnState()
        try:
            unnamed = not self._external_session_id
            client = await self._ensure_client()
            await client.query(content)
            if unnamed:
                self._title_task = asyncio.create_task(self._request_title(client, content))
            if self._host.abort_requested():
                await self.interrupt()
            async for message in client.receive_response():
                await self._handle_message(message, state)
                if self._host.abort_requested():
                    await self.interrupt()
            if state.result is None:
                # SDK 流已结束却没有结果，不能复用这条进程连接。
                await self.close()
        except asyncio.CancelledError:
            await self.close()
            raise
        except CliRuntimeError:
            raise
        except Exception as exc:
            await self.close()
            raise CliRuntimeError(f"Claude Code 进程异常: {type(exc).__name__}: {exc}") from exc
        finally:
            self._client_in_turn = False
            if self._client_exited:
                # 轮次中退出时，让 SDK 先消费已经收到的消息，再清理连接。
                await self.close()

        return await self._finish_result(state)

    async def _remember_external_id(self, external_id: str) -> None:
        if external_id and external_id != self._external_session_id:
            await self._host.remember_external_session_id(external_id)
            self._external_session_id = external_id

    def _on_stderr(self, line: str) -> None:
        text = line.rstrip()
        if text:
            logger.info("claude[%s] stderr: %s", self._startup.session_id, text[:500])

    # ------------------------------------------------------------------
    # 事件翻译
    # ------------------------------------------------------------------
    async def _handle_message(self, message: Any, state: _TurnState) -> None:
        from claude_agent_sdk.types import (
            AssistantMessage, RateLimitEvent, ResultMessage, StreamEvent, SystemMessage, UserMessage,
        )

        if isinstance(message, SystemMessage):
            if message.subtype == "init":
                external_id = message.data.get("session_id")
                if isinstance(external_id, str):
                    await self._remember_external_id(external_id)
                servers = message.data.get("mcp_servers")
                state.mcp_servers = list(servers) if isinstance(servers, list) else []
                logger.info(
                    "claude init: session=%s external=%s model=%s mcp=%s",
                    self._startup.session_id, external_id, message.data.get("model"), state.mcp_servers,
                )
            return
        if isinstance(message, StreamEvent):
            if message.parent_tool_use_id is None:
                await self._handle_stream_event(message.event, state)
            return
        if isinstance(message, AssistantMessage):
            if message.parent_tool_use_id is None:
                await self._handle_assistant(message, state)
            return
        if isinstance(message, UserMessage):
            if message.parent_tool_use_id is None and isinstance(message.content, list):
                await self._handle_tool_results(message, state)
            return
        if isinstance(message, RateLimitEvent):
            info = message.rate_limit_info
            quota: SubscriptionQuota = {"status": info.status}
            if info.resets_at is not None:
                quota["resets_at"] = info.resets_at
            if info.rate_limit_type is not None:
                quota["rate_limit_type"] = info.rate_limit_type
            await self._host.record_usage({}, quota=quota)
            if info.status == "rejected":
                state.rate_limit = quota
            return
        if isinstance(message, ResultMessage):
            state.result = message
            if message.session_id:
                await self._remember_external_id(message.session_id)

    async def _handle_stream_event(self, event: dict[str, Any], state: _TurnState) -> None:
        event_type = event.get("type")
        if event_type == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                state.streaming_blocks[int(event.get("index", 0) or 0)] = {
                    "id": str(block.get("id") or ""),
                    "name": display_tool_name(str(block.get("name") or ""), self._server_name),
                }
            return
        if event_type == "content_block_delta":
            delta = event.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "text_delta" and delta.get("text"):
                await self._host.emit({"type": "token", "content": delta["text"]})
            elif delta_type == "thinking_delta" and delta.get("thinking"):
                await self._host.emit({"type": "reasoning_token", "content": delta["thinking"]})
            elif delta_type == "input_json_delta":
                index = int(event.get("index", 0) or 0)
                info = state.streaming_blocks.get(index, {})
                await self._host.emit({
                    "type": "tool_call_delta",
                    "index": index,
                    "id": info.get("id"),
                    "name": info.get("name"),
                    "args_delta": delta.get("partial_json") or "",
                })
            return
        if event_type == "message_stop":
            state.streaming_blocks.clear()

    async def _handle_assistant(self, message: Any, state: _TurnState) -> None:
        from claude_agent_sdk.types import TextBlock, ThinkingBlock, ToolUseBlock

        texts: list[str] = []
        thinking: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for block in message.content:
            if isinstance(block, TextBlock):
                texts.append(block.text)
            elif isinstance(block, ThinkingBlock):
                thinking.append(block.thinking)
            elif isinstance(block, ToolUseBlock):
                args = block.input if isinstance(block.input, dict) else {"input": block.input}
                tool_calls.append({"id": block.id, "name": display_tool_name(block.name, self._server_name), "args": args})
        text = "".join(texts)
        if text:
            state.assistant_text = text
        if isinstance(message.error, str) and message.error:
            state.assistant_error = message.error
        await self._host.append_projection({
            "type": "assistant", "content": text,
            "tool_calls": tool_calls, "reasoning_content": "".join(thinking),
        })
        for index, call in enumerate(tool_calls):
            state.pending_tools[call["id"]] = call["name"]
            await self._host.emit({
                "type": "tool_start",
                "name": call["name"],
                "args": call["args"],
                "run_id": call["id"],
                "index": index,
            })
        if isinstance(message.usage, dict):
            state.usage_calls += 1
            await self._record_usage(message.usage)

    async def _handle_tool_results(self, message: Any, state: _TurnState) -> None:
        from claude_agent_sdk.types import ToolResultBlock

        for block in message.content:
            if not isinstance(block, ToolResultBlock):
                continue
            name = state.pending_tools.pop(block.tool_use_id, "tool")
            text = tool_result_text(block.content)
            status = "failed" if block.is_error else "completed"
            await self._host.emit({
                "type": "tool_end",
                "name": name,
                "result": text[:2000],
                "run_id": block.tool_use_id,
                "status": status,
            })
            await self._host.append_projection({
                "type": "tool", "content": text, "name": name,
                "tool_call_id": block.tool_use_id, "tool_status": status,
            })

    async def _record_usage(self, usage: dict[str, Any]) -> None:
        """把 Claude 的缓存读写用量归并到标准输入 Token 数。"""
        def token_count(key: str) -> int:
            value = usage.get(key)
            return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

        cached = token_count("cache_read_input_tokens")
        await self._host.record_usage({
            "prompt_tokens": token_count("input_tokens") + cached + token_count("cache_creation_input_tokens"),
            "completion_tokens": token_count("output_tokens"),
            "cached_tokens": cached,
        })

    async def _finish_result(self, state: _TurnState) -> str:
        result = state.result
        if result is None:
            raise CliRuntimeError("Claude Code 未返回本轮结果")
        final_text = (result.result or "").strip() if isinstance(result.result, str) else ""
        final_text = final_text or state.assistant_text
        if result.is_error or result.subtype != "success":
            if self._host.abort_requested():
                return final_text
            if state.rate_limit is not None or result.subtype == "error_max_budget_usd":
                resets_at = (state.rate_limit or {}).get("resets_at")
                raise CliQuotaExhausted(
                    "Claude 订阅额度已用尽（rate limit）"
                    + (f"，窗口重置时间 {resets_at}" if resets_at else ""),
                    resets_at=resets_at,
                )
            details = [str(item) for item in (result.errors or [])]
            if result.api_error_status is not None:
                details.append(f"api_error_status={result.api_error_status}")
            if final_text:
                details.append(final_text[:300])
            detail = "; ".join(details)
            logger.warning(
                "Claude Code 本轮失败: session=%s subtype=%s is_error=%s assistant_error=%s detail=%s",
                self._startup.session_id, result.subtype, result.is_error, state.assistant_error, detail,
            )
            message = f"Claude Code 本轮失败: {result.subtype}" + (f"（{detail}）" if detail else "")
            provider_failure = classify_cli_failure(state.assistant_error, result.api_error_status)
            if provider_failure is not None:
                code, status_code = provider_failure
                if code == "quota_exhausted":
                    raise CliQuotaExhausted(message)
                raise CliProviderError(message, code=code, status_code=status_code)
            raise CliRuntimeError(message, code=_RESULT_ERROR_CODES.get(result.subtype, "session_failed"))
        if isinstance(result.usage, dict) and state.usage_calls == 0:
            await self._record_usage(result.usage)
        return final_text
