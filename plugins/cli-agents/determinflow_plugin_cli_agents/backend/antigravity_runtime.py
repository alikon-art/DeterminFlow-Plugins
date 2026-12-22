"""Delegate DeterminFlow sessions to Antigravity ACP."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from src.extension_api import CliProviderError, CliQuotaExhausted, CliRuntimeError, SessionRuntimeHost, SessionRuntimeStart

from .acp_rpc import AcpDisconnected, AcpRpc, AcpRpcError
from .antigravity_launch import DELEGATION_TOOLS
from .antigravity_probe import (
    AntigravitySignInRequired, authenticate, initialize, login_reason, needs_sign_in,
    prepare_account, start_acp, unavailable,
)
from .antigravity_turn import AntigravityTurn, merge_tool, tool_name, usage_tokens
from .session_title import accept_title_update

_INSTRUCTIONS = "需要委派时使用 DF 的 create_sub_session，需要提问时使用 DF 的问用户工具。"
_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
_CANCEL_TIMEOUT = 2


def _option(options: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next((item for item in options if item.get("id") == name), {})


def _effort(requested: str, choices: list[dict[str, Any]]) -> str | None:
    if requested not in _EFFORTS:
        return None
    values = {item.get("value") for item in choices}
    available = [level for level in _EFFORTS if level in values]
    matches = [level for level in available if _EFFORTS.index(level) <= _EFFORTS.index(requested)]
    return matches[-1] if matches else (available[0] if available else None)


async def _configure(
    rpc: AcpRpc, session_id: str, recovered: dict[str, Any], model: str, effort: str,
) -> None:
    async def select(key: str, value: str, label: str) -> list[dict[str, Any]]:
        response = await rpc.request("session/set_config_option", {
            "sessionId": session_id, "configId": key, "value": value,
        })
        selected = response.get("configOptions") or []
        if _option(selected, key).get("currentValue") != value:
            raise unavailable(f"Antigravity 未选中配置的{label}")
        return selected

    options = await select("model", model, "模型") if model else recovered.get("configOptions") or []
    if desired := _effort(effort, _option(options, "thought_level").get("options") or []):
        await select("thought_level", desired, "思考档位")


def _delegation_request(tool: dict[str, Any]) -> bool:
    meta = tool.get("_meta") or {}
    title = tool_name(tool, "")
    if meta.get("is_mcp_tool_call") or title.startswith("mcp_") or str(tool.get("title", "")).startswith("MCP Tool "):
        return False
    swarm = (meta.get("antigravity") or {}).get("swarm") or {}
    name = swarm.get("tool") or title
    if name == "swarm":
        args = tool.get("rawInput")
        action = swarm.get("action") or (args.get("action") if isinstance(args, dict) else None)
        # A missing action is ambiguous until the tool's full notification arrives.
        return not action or str(action).lower() == "add"
    return name in DELEGATION_TOOLS or name in ("start_subagent", "ask_question")


class AntigravityCliSessionRuntime:
    kind = "cli_antigravity"

    def __init__(self, host: SessionRuntimeHost, startup: SessionRuntimeStart) -> None:
        self._host = host
        self._startup = startup
        self._session_id = startup.external_session_id
        self._account: Path | None = None
        self._bridge_name = ""
        self._rpc: AcpRpc | None = None
        self._opening: asyncio.Task[AcpRpc] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._turn: AntigravityTurn | None = None
        self._prompt_finished = asyncio.Event()
        self._tools: dict[str, dict[str, Any]] = {}
        self._connected = False
        self._disconnect_reported = False
        self._needs_reconnect = False

    async def _open(self) -> AcpRpc:
        cli_path = self._startup.provider["cli_path"]
        cwd = self._startup.workspace_path
        account = self._account = await asyncio.to_thread(prepare_account, self._startup.provider.get("provider_id"))
        try:
            rpc = self._rpc = await start_acp(
                cli_path, account, cwd, self._report_disconnected, self._on_notification, self._on_request,
            )
            await initialize(rpc)
            await authenticate(rpc, account)
            bridge = self._host.bridge_launch()
            self._bridge_name = bridge["name"]
            params = {
                "cwd": cwd,
                "mcpServers": [{
                    "name": self._bridge_name, "command": bridge["command"], "args": bridge["args"],
                    "env": [{"name": name, "value": value} for name, value in bridge["env"].items()],
                }],
                "_meta": {"antigravity": {"systemPrompt": {
                    "append": f"{self._host.system_prompt()['text']}\n\n{_INSTRUCTIONS}",
                }}},
            }
            session_id = self._session_id
            if session_id:
                response = await self._resume(rpc, session_id, params)
            else:
                response = await rpc.request("session/new", params)
                session_id = response.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise unavailable("Antigravity 未返回会话 ID")
            await _configure(
                rpc, session_id, response, self._startup.model_name,
                self._startup.model_params.get("reasoning_effort") or "",
            )
            if self._session_id is None:
                await self._host.remember_external_session_id(session_id)
                self._session_id = session_id
            if not rpc.alive or self._close_task is not None:
                raise AcpDisconnected()
            self._connected = True
            self._host.report_connected(True)
            return rpc
        except AntigravitySignInRequired:
            raise unavailable(login_reason(cli_path, account)) from None
        except AcpRpcError as exc:
            if needs_sign_in(exc.error):
                raise unavailable(login_reason(cli_path, account)) from None
            raise unavailable("Antigravity 无法建立 ACP 会话或应用模型配置") from None
        except (OSError, TimeoutError, AcpDisconnected):
            raise unavailable("无法连接或初始化 Antigravity ACP") from None

    async def _resume(self, rpc: AcpRpc, session_id: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await rpc.request("session/resume", {**params, "sessionId": session_id})
        except AcpRpcError as exc:
            if needs_sign_in(exc.error):
                raise
            raise unavailable("Antigravity 会话恢复失败，已保留原会话 ID") from None
        except (AcpDisconnected, TimeoutError):
            raise unavailable("Antigravity 会话恢复失败，已保留原会话 ID") from None
        if response.get("sessionId") and response["sessionId"] != session_id:
            raise unavailable("Antigravity 会话恢复失败：返回了不同会话 ID，已保留原会话 ID")
        return response

    def _in_turn(self) -> bool:
        # The reader can receive an idle update in the same read as the prompt response.
        return bool(self._turn and self._turn.prompt_pending and self._rpc and self._rpc.request_pending)

    def _on_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "session/elicitation":
            return {"result": {"action": "decline"}}
        if method != "session/request_permission":
            return {"error": {"code": -32601, "message": "Unsupported client method"}}
        tool = params.get("toolCall") or {}
        call_id = tool.get("toolCallId")
        if isinstance(call_id, str) and call_id.startswith("interaction_"):
            return {"result": {"outcome": {"outcome": "cancelled"}}}
        previous = self._tools.get(call_id, {}) if isinstance(call_id, str) else {}
        merged = merge_tool(previous, tool)
        active = self._in_turn() and params.get("sessionId", self._session_id) == self._session_id
        kind = "reject_once" if _delegation_request(merged) or not active else "allow_once"
        for option in params.get("options") or []:
            if option.get("kind") == kind and isinstance(option.get("optionId"), str):
                return {"result": {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}}
        return {"result": {"outcome": {"outcome": "cancelled"}}}

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update" or not self._connected or params.get("sessionId") != self._session_id:
            return
        update = params.get("update") or {}
        if await accept_title_update(self._host, update):
            return
        if not self._in_turn():
            self._needs_reconnect = True
            return
        if update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
            call_id = update.get("toolCallId")
            if isinstance(call_id, str):
                update = self._tools[call_id] = merge_tool(self._tools.get(call_id, {}), update)
        turn = self._turn
        assert turn is not None
        await turn.remember_id(params)
        await turn.accept(update, self._bridge_name)

    def _report_disconnected(self) -> None:
        self._connected = False
        if not self._disconnect_reported:
            self._disconnect_reported = True
            self._host.report_connected(False)

    async def _connection(self) -> AcpRpc:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
        if self._rpc is not None:
            if self._rpc.alive and not self._needs_reconnect:
                return self._rpc
            await self.close()
        self._close_task = None
        self._needs_reconnect = False
        self._disconnect_reported = False
        opening = self._opening = asyncio.create_task(self._open())
        try:
            return await asyncio.shield(opening)
        finally:
            if opening.done() and self._opening is opening:
                self._opening = None

    async def _disconnect(self) -> None:
        opening, self._opening = self._opening, None
        if opening is not None:
            opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)
        rpc, self._rpc = self._rpc, None
        if rpc is not None:
            await rpc.close()

    async def close(self) -> None:
        if self._close_task is None:
            self._report_disconnected()
            self._close_task = asyncio.create_task(self._disconnect())
        await asyncio.shield(self._close_task)

    async def interrupt(self) -> None:
        turn, rpc = self._turn, self._rpc
        if turn is None:
            return
        turn.interrupt_requested = True
        if not self._in_turn() or turn.interrupt_sent or rpc is None or not rpc.alive:
            return
        turn.interrupt_sent = True
        try:
            async with asyncio.timeout(_CANCEL_TIMEOUT):
                await rpc.notify("session/cancel", {"sessionId": self._session_id})
                await self._prompt_finished.wait()
        except AcpDisconnected:
            pass
        except TimeoutError:
            if self._turn is turn and self._rpc is rpc:
                await self.close()

    def _auth_failure(self) -> CliProviderError:
        assert self._account is not None
        return CliProviderError(
            login_reason(self._startup.provider["cli_path"], self._account),
            code="authentication_failed", status_code=401,
        )

    async def run_turn(self, content: str) -> str:
        if self._turn is not None:
            raise CliRuntimeError("Antigravity 会话已有正在执行的轮次")
        turn = self._turn = AntigravityTurn(self._host)
        self._prompt_finished.clear()
        try:
            rpc = await self._connection()
            if turn.interrupt_requested or self._host.abort_requested():
                return ""
            turn.prompt_pending = True
            response = await rpc.request("session/prompt", {
                "sessionId": self._session_id, "prompt": [{"type": "text", "text": content}],
            }, timeout=None)
            turn.prompt_pending = False
            self._prompt_finished.set()
            await turn.remember_id(response)
            await turn.finish("Antigravity 未报告工具结束")
            if response.get("stopReason") == "refusal":
                raise CliQuotaExhausted("Antigravity 订阅额度已用尽")
            tokens = usage_tokens(response.get("usage") or {}) or turn.tokens
            if any(tokens.values()):
                await self._host.record_usage(tokens)
            return "".join(turn.text)
        except AntigravitySignInRequired:
            await self.close()
            await turn.finish("Antigravity 登录失效")
            raise self._auth_failure() from None
        except AcpRpcError as exc:
            await self.close()
            await turn.finish("Antigravity 本轮失败")
            if needs_sign_in(exc.error):
                raise self._auth_failure() from None
            raise CliRuntimeError("Antigravity 无法完成本轮") from None
        except AcpDisconnected:
            await self.close()
            await turn.finish("Antigravity 本轮已取消" if turn.interrupt_requested else "Antigravity ACP 已断开")
            if turn.interrupt_requested:
                return "".join(turn.text)
            raise CliRuntimeError("Antigravity 在本轮结束前断开") from None
        except (asyncio.CancelledError, CliRuntimeError):
            await self.close()
            raise
        except Exception:
            await self.close()
            await turn.finish("Antigravity 本轮执行异常")
            raise CliRuntimeError("Antigravity 本轮执行异常") from None
        finally:
            self._prompt_finished.set()
            self._tools.clear()
            self._turn = None
