"""将 Codex 轮次通知转换为宿主事件、投影、用量与公开错误。"""
from __future__ import annotations

import json
from typing import Any

from src.extension_api import CliProviderError, CliQuotaExhausted, CliRuntimeError, SessionRuntimeHost, SubscriptionQuota

from .tool_output import IMAGE_PLACEHOLDER, drop_images

_EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}
_QUOTA_ERRORS = {
    "sessionBudgetExceeded", "usageLimitExceeded", "apiKeySpendLimitExceeded",
    "projectSpendLimitExceeded", "organizationSpendLimitExceeded",
}
_SERVICE_ERRORS = {
    "serverOverloaded", "internalServerError", "flexUnavailable", "policyCapacityUnavailable",
    "httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
    "responseTooManyFailedAttempts",
}
# 当前 Codex 会把 UsageNotIncluded 译成 usageLimitExceeded。通知若直接给出 usageNotIncluded，按模型不可用处理。
_MODEL_UNAVAILABLE = {"modelNotFound", "usageNotIncluded"}
# CodexErrorInfo 的请求非法变体名叫 badRequest。通知若仍给出 invalidRequest，同样视为请求被拒绝。
_BAD_REQUEST = {"badRequest", "invalidRequest"}
_STREAM_INTERRUPTED = {"responseStreamConnectionFailed", "responseStreamDisconnected"}
_NETWORK_UNAVAILABLE = {"httpConnectionFailed"}
_DELTAS = {
    "item/agentMessage/delta": ("text", "token"),
    "item/reasoning/textDelta": ("reasoning", "reasoning_token"),
    "item/reasoning/summaryTextDelta": ("summary", "reasoning_token"),
}
_TOOL_ARGS = {
    "commandExecution": ("command", "cwd"),
    "fileChange": ("changes",),
    "webSearch": ("query",),
    "imageView": ("path",),
    "imageGeneration": ("inputImages",),
    "sleep": ("durationMs",),
}


def reasoning_effort(value: Any) -> str | None:
    # Codex 把 ultra 与主动多 Agent 执行关联。DF 使用常规档位，最高档为 xhigh。
    return _EFFORT.get(value) if isinstance(value, str) else None


def _codex_error_parts(error: dict[str, Any]) -> tuple[Any, Any]:
    info = error.get("codexErrorInfo")
    if info is None and isinstance(error.get("data"), dict):
        info = error["data"].get("codexErrorInfo")
    code = info
    status = error.get("code")
    if isinstance(info, dict) and info:
        code, detail = next(iter(info.items()))
        if isinstance(detail, dict):
            status = detail.get("httpStatusCode") or status
    return code, status


def _retry_attempt(params: dict[str, Any]) -> int | None:
    """从 willRetry 通知的 message 里取出 Reconnecting... n/m 的 n。解析不到时返回 None。"""
    error = params.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str):
        return None
    for index, char in enumerate(message):
        if char != "/" or index == 0:
            continue
        left = index - 1
        while left >= 0 and message[left].isdigit():
            left -= 1
        right = index + 1
        while right < len(message) and message[right].isdigit():
            right += 1
        if left + 1 < index and right > index + 1:
            attempt = int(message[left + 1:index])
            if attempt >= 1:
                return attempt
    return None


def _retry_reason(error: dict[str, Any]) -> str | None:
    code, status = _codex_error_parts(error)
    if code == "rateLimitExceeded":
        return "rate_limited"
    if isinstance(code, str) and code in _NETWORK_UNAVAILABLE:
        return "network_unavailable"
    if isinstance(code, str) and code in _STREAM_INTERRUPTED:
        return "stream_interrupted"
    if isinstance(code, str) and code in _SERVICE_ERRORS:
        return "service_unavailable"
    if status == 429:
        return "rate_limited"
    if isinstance(status, int) and 500 <= status < 600:
        return "service_unavailable"
    return None


def _model_retry_event(
    phase: str, *, attempt: int | None = None, reason: str | None = None, truncate: bool = False,
) -> dict[str, Any]:
    return {
        "type": "model_retry",
        "phase": phase,
        "attempt": attempt,
        "delay_ms": None,
        "retry_at": None,
        "reason": reason,
        "budget_remaining_ms": None,
        "truncate": truncate,
    }


def codex_failure(error: dict[str, Any], quota: SubscriptionQuota | None = None) -> CliRuntimeError:
    code, status = _codex_error_parts(error)
    # 公开文案使用固定内容，避免传出厂商错误、配置路径或凭据片段。
    if (isinstance(code, str) and code in _QUOTA_ERRORS) or status == 402:
        return CliQuotaExhausted("Codex 订阅额度已用尽", resets_at=(quota or {}).get("resets_at"))
    if isinstance(code, str) and code in _MODEL_UNAVAILABLE:
        return CliProviderError("当前账号不能使用该模型", code="model_unavailable", status_code=404)
    if code == "unauthorized" or status in (401, 403):
        return CliProviderError(
            "Codex 登录已失效或需要重新登录", code="authentication_failed",
            status_code=status if status in (401, 403) else 401,
        )
    if code == "rateLimitExceeded" or status == 429:
        return CliProviderError("Codex 请求过于频繁", code="rate_limited", status_code=429)
    has_server_status = isinstance(status, int) and 500 <= status < 600
    if (isinstance(code, str) and code in _SERVICE_ERRORS) or has_server_status:
        return CliProviderError(
            "Codex 服务暂不可用", code="service_unavailable", status_code=status if has_server_status else 503,
        )
    if (isinstance(code, str) and code in _BAD_REQUEST) or status == 400:
        return CliProviderError("模型请求被拒绝", code="bad_request", status_code=400)
    return CliRuntimeError("Codex 本轮执行失败")


def _quota_snapshot(limits: dict[str, Any]) -> SubscriptionQuota | None:
    windows = [
        window for name in ("primary", "secondary")
        if (window := limits.get(name)) is not None
    ]
    window = max(windows, key=lambda item: (item["usedPercent"], item.get("resetsAt") or 0), default={})
    used = window.get("usedPercent", 0)
    spend_control = limits.get("spendControlReached")
    rejected = spend_control or limits.get("rateLimitReachedType") or used >= 100
    if not window and not rejected:
        return None
    if spend_control and limits.get("individualLimit"):
        window = limits["individualLimit"]
    quota: SubscriptionQuota = {
        "status": "rejected" if rejected else "allowed_warning" if used >= 90 else "allowed",
    }
    duration = window.get("windowDurationMins")
    if duration == 300:
        quota["rate_limit_type"] = "five_hour"
    elif duration == 10080:
        quota["rate_limit_type"] = "seven_day"
    resets_at = window.get("resetsAt")
    if isinstance(resets_at, int):
        quota["resets_at"] = resets_at
    return quota


def _tool_result(item: dict[str, Any]) -> str:
    kind = item["type"]
    if kind == "commandExecution":
        return item.get("aggregatedOutput") or ""
    if kind == "mcpToolCall":
        if item.get("error"):
            return item["error"]["message"]
        result = item.get("result") or {}
        content = result.get("content") or result.get("structuredContent")
    elif kind == "dynamicToolCall":
        content = item.get("contentItems")
    elif kind == "webSearch":
        content = item.get("results")
    elif kind == "imageGeneration":
        return item.get("savedPath") or ""
    else:
        return ""
    content = drop_images(content)
    if content == IMAGE_PLACEHOLDER:
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"] if isinstance(part, dict) and isinstance(part.get("text"), str)
            else json.dumps(part, ensure_ascii=False)
            for part in content
        )
    return json.dumps(content, ensure_ascii=False) if content is not None else ""


class CodexTurn:
    def __init__(self, host: SessionRuntimeHost) -> None:
        self.host = host
        self.id: str | None = None
        self.interrupt_requested = False
        self.interrupt_sent = False
        self.quota: SubscriptionQuota | None = None
        self._usage_total: dict[str, int] | None = None
        self._pending_tools: set[str] = set()
        self._completed_items: set[str] = set()
        self._deltas: dict[str, dict[str, str]] = {}
        self._last_text = ""
        self._answer = ""
        self._error: dict[str, Any] | None = None
        self._awaiting_model_retry_resume = False

    async def remember_id(self, turn_id: str) -> None:
        if self.id is None and turn_id:
            self.id = turn_id
            await self.host.remember_provider_turn_id(turn_id)

    def _host_supports_model_retry(self) -> bool:
        return "model_retry" in getattr(self.host, "supported_events", ())

    async def _emit_model_retry_waiting(self, params: dict[str, Any]) -> None:
        pending = [item_id for item_id in self._deltas if item_id not in self._completed_items]
        for item_id in pending:
            self._deltas.pop(item_id, None)
        if not self._host_supports_model_retry():
            return
        error = params.get("error") if isinstance(params.get("error"), dict) else {}
        await self.host.emit(_model_retry_event(
            "waiting", attempt=_retry_attempt(params), reason=_retry_reason(error), truncate=bool(pending),
        ))
        self._awaiting_model_retry_resume = True

    async def _emit_model_retry_resumed(self) -> None:
        if not self._awaiting_model_retry_resume:
            return
        self._awaiting_model_retry_resume = False
        await self.host.emit(_model_retry_event("resumed"))

    async def accept(self, method: str, params: dict[str, Any], bridge_name: str) -> None:
        if method in _DELTAS:
            field, event = _DELTAS[method]
            item_id, delta = params["itemId"], params["delta"]
            if delta and item_id not in self._completed_items:
                await self._emit_model_retry_resumed()
                parts = self._deltas.setdefault(item_id, {})
                parts[field] = parts.get(field, "") + delta
                await self.host.emit({"type": event, "content": delta})
        elif method == "item/started":
            await self._emit_model_retry_resumed()
            await self._start_tool(params["item"], bridge_name)
        elif method == "item/completed":
            await self._complete_item(params["item"], bridge_name)
        elif method == "thread/tokenUsage/updated":
            usage = params["tokenUsage"]
            if usage["total"] != self._usage_total:
                self._usage_total = usage["total"]
                last = usage["last"]
                await self.host.record_usage({
                    "prompt_tokens": last["inputTokens"],
                    "completion_tokens": last["outputTokens"],
                    "cached_tokens": last["cachedInputTokens"],
                    "reasoning_tokens": last["reasoningOutputTokens"],
                })
        elif method == "account/rateLimits/updated":
            quota = _quota_snapshot(params["rateLimits"])
            if quota:
                self.quota = quota
                await self.host.record_usage({}, quota=quota)
        elif method == "error":
            if params["willRetry"]:
                await self._emit_model_retry_waiting(params)
            else:
                self._error = params["error"]

    async def _start_tool(self, item: dict[str, Any], bridge_name: str) -> str | None:
        kind = item["type"]
        if kind in ("mcpToolCall", "dynamicToolCall"):
            name = item["tool"]
            if kind == "mcpToolCall" and item["server"] == bridge_name:
                name = name.removeprefix(f"mcp__{bridge_name}__")
            args = item["arguments"]
            if not isinstance(args, dict):
                args = {"input": args}
        elif kind in _TOOL_ARGS:
            name = kind
            args = {key: item[key] for key in _TOOL_ARGS[kind] if key in item}
        else:
            return None
        item_id = item["id"]
        if item_id not in self._pending_tools and item_id not in self._completed_items:
            self._pending_tools.add(item_id)
            await self.host.emit({"type": "tool_start", "name": name, "args": args, "run_id": item_id})
            await self.host.append_projection({
                "type": "assistant", "content": "", "tool_calls": [{"id": item_id, "name": name, "args": args}],
            })
        return name

    async def _complete_item(self, item: dict[str, Any], bridge_name: str) -> None:
        item_id, kind = item["id"], item["type"]
        if item_id in self._completed_items:
            return
        deltas = self._deltas.pop(item_id, {})
        if kind == "agentMessage":
            text = item.get("text") or deltas.get("text", "")
            if text:
                self._last_text = text
                if item.get("phase") == "final_answer":
                    self._answer = text
                if not deltas:
                    await self.host.emit({"type": "token", "content": text})
                await self.host.append_projection({"type": "assistant", "content": text})
        elif kind == "reasoning":
            text = "\n".join(item.get("summary") or item.get("content") or [])
            text = text or deltas.get("summary") or deltas.get("reasoning", "")
            if text:
                if not deltas:
                    await self.host.emit({"type": "reasoning_token", "content": text})
                await self.host.append_projection({"type": "assistant", "content": "", "reasoning_content": text})
        elif (name := await self._start_tool(item, bridge_name)) is not None:
            self._pending_tools.discard(item_id)
            status = "failed" if item.get("status") in {"failed", "declined"} or item.get("success") is False else "completed"
            result = _tool_result(item)
            await self.host.emit({
                "type": "tool_end", "name": name, "run_id": item_id, "status": status, "result": result[:2000],
            })
            await self.host.append_projection({
                "type": "tool", "content": result, "name": name,
                "tool_call_id": item_id, "tool_status": status,
            })
        self._completed_items.add(item_id)

    async def finish(self, turn: dict[str, Any], bridge_name: str) -> str:
        status = turn["status"]
        if status == "failed" and not self.host.abort_requested():
            error = turn.get("error") or self._error or {}
            if self._error and not error.get("codexErrorInfo"):
                error = self._error
            quota = self.quota if self.quota and self.quota.get("status") == "rejected" else None
            raise codex_failure(error, quota)
        for item in turn["items"]:
            await self._complete_item(item, bridge_name)
        for item_id, parts in list(self._deltas.items()):
            kind = "agentMessage" if "text" in parts else "reasoning"
            await self._complete_item({"id": item_id, "type": kind}, bridge_name)
        return self._answer or self._last_text
