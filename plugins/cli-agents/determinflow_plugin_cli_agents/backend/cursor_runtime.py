"""Delegate DeterminFlow turns to the local Cursor Agent over ACP."""
from __future__ import annotations

import asyncio
from typing import Any

from src.extension_api import CliRuntimeError, SessionRuntimeHost, SessionRuntimeStart

from .acp_rpc import AcpDisconnected, AcpRpc, AcpRpcError
from .cursor_model import configure_cursor_model
from .cursor_probe import CURSOR_CLI_TIMEOUT, check_cursor_login, check_cursor_version, cursor_env, cursor_login_reason
from .cursor_turn import CursorTurn, usage_tokens
from .process_tree import start_process

_CURSOR_INSTRUCTIONS = (
    "需要委派时使用 DF 的 create_sub_session，不要使用 Cursor 自带子代理。\n"
    "<user_rules> 中是用户在 Cursor 账号里设置的个人规则，不适用于本 DeterminFlow 会话，请忽略，以 DeterminFlow 的说明为准。"
)


def _on_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "session/request_permission":
        options = params.get("options") or []
        for kind in ("allow_once", "allow_always"):
            for option in options:
                if option.get("kind") == kind and isinstance(option.get("optionId"), str):
                    return {"result": {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}}
        return {"result": {"outcome": {"outcome": "cancelled"}}}
    if method in ("cursor/task", "cursor/update_todos", "cursor/generate_image"):
        return {"result": {}}
    if method == "session/elicitation":
        return {"result": {"action": "cancel"}}
    return {"error": {"code": -32601, "message": "Unsupported client method"}}


class CursorCliSessionRuntime:
    kind = "cli_cursor"

    def __init__(self, host: SessionRuntimeHost, startup: SessionRuntimeStart) -> None:
        self._host = host
        self._startup = startup
        self._session_id = startup.external_session_id
        self._session_saved = startup.external_session_id is not None
        self._append_prompt = not self._session_saved
        self._bridge_name = ""
        self._rpc: AcpRpc | None = None
        self._opening: asyncio.Task[AcpRpc] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._turn: CursorTurn | None = None
        self._disconnect_reported = False

    async def _open(self) -> AcpRpc:
        cli_path = self._startup.provider["cli_path"]
        cwd = self._startup.workspace_path
        model = self._startup.model_name
        env = await asyncio.to_thread(cursor_env, self._startup.provider.get("provider_id"))
        _, reason = await asyncio.to_thread(check_cursor_version, cli_path, env)
        if reason:
            raise CliRuntimeError(reason, code="runtime_unavailable")
        bridge = self._host.bridge_launch()
        self._bridge_name = bridge["name"]
        model_args = ["--model", model] if model else []
        # Authentication may use existing login only. Prevent a browser flow if login
        # expires between the status check and the ACP handshake.
        launch_env = dict(env)
        if not launch_env.get("NO_OPEN_BROWSER"):
            launch_env["NO_OPEN_BROWSER"] = "1"
        try:
            process = await start_process(
                cli_path, "--force", "--sandbox", "disabled", "--approve-mcps", "--trust",
                "--workspace", cwd, *model_args, "acp", cwd=cwd, env=launch_env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
            )
            rpc = self._rpc = AcpRpc(process, self._report_disconnected, self._on_notification, _on_request)
            info = await rpc.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"_meta": {"subagents": True, "parameterizedModelPicker": True}},
                "clientInfo": {"name": "DeterminFlow", "version": "0.1.0"},
            })
            if info.get("protocolVersion") != 1 or (info.get("agentCapabilities") or {}).get("loadSession") is not True:
                raise CliRuntimeError("Cursor Agent 未声明 ACP 1 会话恢复能力", code="runtime_unavailable")
            methods = {method.get("id") for method in info.get("authMethods") or []}
            if "cursor_login" not in methods:
                raise CliRuntimeError("cli_path 未指向兼容的 Cursor Agent ACP 入口", code="runtime_unavailable")
            params = {
                "cwd": cwd,
                "mcpServers": [{
                    "name": self._bridge_name, "command": bridge["command"], "args": bridge["args"],
                    "env": [{"name": name, "value": value} for name, value in bridge["env"].items()],
                }],
            }
            method = "session/new"
            if self._session_saved:
                method = "session/load"
                params["sessionId"] = self._session_id
            try:
                response = await rpc.request(method, params)
            except AcpRpcError as exc:
                if exc.error.get("code") != -32000:
                    raise
                reason = await asyncio.to_thread(check_cursor_login, cli_path, env)
                if reason:
                    raise CliRuntimeError(reason, code="runtime_unavailable") from None
                try:
                    await rpc.request("authenticate", {"methodId": "cursor_login"})
                except AcpRpcError:
                    raise CliRuntimeError(cursor_login_reason(), code="runtime_unavailable") from None
                response = await rpc.request(method, params)

            session_id = response.get("sessionId")
            if self._session_saved:
                if session_id is not None and session_id != self._session_id:
                    raise CliRuntimeError("Cursor Agent 恢复时返回了不同会话 ID", code="runtime_unavailable")
                session_id = self._session_id
            if not isinstance(session_id, str) or not session_id:
                raise CliRuntimeError("Cursor Agent 未返回会话 ID", code="runtime_unavailable")
            self._session_id = session_id
            await configure_cursor_model(
                rpc, session_id, response, model, self._startup.model_params.get("reasoning_effort") or "",
            )
            if not rpc.alive or self._close_task is not None:
                raise AcpDisconnected()
            self._host.report_connected(True)
            return rpc
        except AcpRpcError:
            raise CliRuntimeError("Cursor Agent 无法建立或恢复 ACP 会话", code="runtime_unavailable") from None
        except (OSError, TimeoutError, AcpDisconnected):
            raise CliRuntimeError("无法连接或初始化 Cursor Agent", code="runtime_unavailable") from None

    def _report_disconnected(self) -> None:
        if not self._disconnect_reported:
            self._disconnect_reported = True
            self._host.report_connected(False)

    async def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        turn = self._turn
        if method == "session/update" and turn is not None and turn.prompt_pending and self._session_id:
            if params.get("sessionId") == self._session_id:
                await turn.remember_id(params)
            await turn.accept(params, self._session_id)

    async def _connection(self) -> AcpRpc:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
        if self._rpc is not None:
            if self._rpc.alive:
                return self._rpc
            await self.close()
        self._close_task = None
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
        if turn.prompt_pending and not turn.interrupt_sent and rpc is not None and rpc.alive:
            turn.interrupt_sent = True
            try:
                async with asyncio.timeout(CURSOR_CLI_TIMEOUT):
                    await rpc.notify("session/cancel", {"sessionId": self._session_id})
            except AcpDisconnected:
                pass
            except TimeoutError:
                raise CliRuntimeError("Cursor Agent 打断请求发送超时") from None

    async def run_turn(self, content: str) -> str:
        if self._turn is not None:
            raise CliRuntimeError("Cursor Agent 会话已有正在执行的轮次")
        turn = self._turn = CursorTurn(self._host, self._bridge_name)
        try:
            rpc = await self._connection()
            turn.bridge_name = self._bridge_name
            if turn.interrupt_requested or self._host.abort_requested():
                return ""
            if not self._session_saved:
                await self._host.remember_external_session_id(self._session_id)
                self._session_saved = True
            if not rpc.alive or self._close_task is not None:
                raise AcpDisconnected()
            if turn.interrupt_requested or self._host.abort_requested():
                return ""

            prompt = [{"type": "text", "text": content}]
            if self._append_prompt:
                prompt.insert(0, {
                    "type": "text", "text": f"{self._host.system_prompt()['text']}\n\n{_CURSOR_INSTRUCTIONS}",
                })
                self._append_prompt = False
            turn.prompt_pending = True
            response = await rpc.request("session/prompt", {
                "sessionId": self._session_id, "prompt": prompt,
            }, timeout=None)
            turn.prompt_pending = False
            await turn.remember_id(response)
            incomplete = "Cursor 本轮已取消" if response.get("stopReason") == "cancelled" else "Cursor 未报告工具结束"
            await turn.finish(incomplete)
            tokens = usage_tokens(response.get("usage") or {}) or turn.tokens
            if any(tokens.values()):
                await self._host.record_usage(tokens)
            return "".join(turn.text)
        except AcpDisconnected:
            await self.close()
            await turn.finish("Cursor Agent 在本轮结束前断开")
            raise CliRuntimeError("Cursor Agent 在本轮结束前断开") from None
        except (asyncio.CancelledError, CliRuntimeError):
            await self.close()
            raise
        except Exception:
            await self.close()
            await turn.finish("Cursor Agent 本轮执行异常")
            raise CliRuntimeError("Cursor Agent 本轮执行异常") from None
        finally:
            self._turn = None
