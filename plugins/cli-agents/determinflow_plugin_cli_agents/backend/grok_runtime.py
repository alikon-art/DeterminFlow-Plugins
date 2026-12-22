"""Delegate a DeterminFlow session to Grok Build over ACP."""
from __future__ import annotations

import asyncio
from typing import Any

from src.extension_api import CliProviderError, CliRuntimeError, SessionRuntimeHost, SessionRuntimeStart

from .cli_home import CliProviderIdError
from .grok_config import prepare_grok_config
from .grok_probe import GROK_CLI_TIMEOUT, check_grok_version, grok_env, grok_login_reason
from .grok_rpc import GrokDisconnected, GrokRpc, GrokRpcError
from .grok_turn import GrokTurn, grok_failure, reasoning_effort, usage_tokens
from .process_tree import start_process
from .session_title import accept_title_update

# 这两个开关只在 agent 子命令之前被接受。--no-plan 放在 agent 后面会被拒绝。
_DISABLED_BUILTIN_TOOLS = "ask_user_question,enter_plan_mode,exit_plan_mode"


class GrokCliSessionRuntime:
    kind = "cli_grok"

    def __init__(self, host: SessionRuntimeHost, startup: SessionRuntimeStart) -> None:
        self._host = host
        self._startup = startup
        self._session_id = startup.external_session_id
        self._bridge_name = ""
        self._rpc: GrokRpc | None = None
        self._opening: asyncio.Task[GrokRpc] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._turn: GrokTurn | None = None
        self._usage: dict[str, int] = {}
        self._disconnect_reported = False

    async def _open(self) -> GrokRpc:
        cli_path = self._startup.provider["cli_path"]
        cwd = self._startup.workspace_path
        try:
            env = await asyncio.to_thread(grok_env, self._startup.provider.get("provider_id"))
        except CliProviderIdError:
            raise
        except (OSError, RuntimeError, ValueError):
            raise CliRuntimeError("无法准备 Grok Build 专用配置目录", code="runtime_unavailable") from None
        _, reason = await asyncio.to_thread(check_grok_version, cli_path, env)
        if reason:
            raise CliRuntimeError(reason, code="runtime_unavailable")
        bridge = self._host.bridge_launch()
        self._bridge_name = bridge["name"]
        await asyncio.to_thread(prepare_grok_config, cli_path, env, cwd, self._bridge_name)
        model = self._startup.model_name
        model_args = ["--model", model] if model else []
        try:
            process = await start_process(
                cli_path, "--no-plan", "--disallowed-tools", _DISABLED_BUILTIN_TOOLS,
                "agent", "--no-leader", "--always-approve", *model_args, "stdio",
                cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
            )
            rpc = self._rpc = GrokRpc(process, self._report_disconnected, self._accept_update)
            info = await rpc.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            if info.get("protocolVersion") != 1 or (info.get("agentCapabilities") or {}).get("loadSession") is not True:
                raise CliRuntimeError("Grok Build 未声明 ACP 1 会话恢复能力", code="runtime_unavailable")
            params = {
                "cwd": cwd,
                "mcpServers": [{
                    "name": self._bridge_name, "command": bridge["command"], "args": bridge["args"],
                    "env": [{"name": name, "value": value} for name, value in bridge["env"].items()],
                }],
                "_meta": {"rules": self._host.system_prompt()["text"]},
            }
            if self._session_id:
                response = await rpc.request("session/load", {**params, "sessionId": self._session_id})
                loaded = response.get("sessionId") or (response.get("_meta") or {}).get("sessionId")
                if loaded is not None and loaded != self._session_id:
                    raise CliRuntimeError("Grok Build 恢复时返回了不同会话 ID", code="runtime_unavailable")
            else:
                response = await rpc.request("session/new", params)
                session_id = response.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise CliRuntimeError("Grok Build 未返回会话 ID", code="runtime_unavailable")
                await self._host.remember_external_session_id(session_id)
                self._session_id = session_id
            await self._configure(rpc, response)
            await self._check_bridge(rpc)
            self._usage = await self._read_usage(rpc)
            if not rpc.alive or (self._close_task is not None and not self._close_task.done()):
                raise GrokDisconnected()
            self._host.report_connected(True)
            return rpc
        except GrokRpcError as exc:
            error = grok_failure(exc.error)
            if isinstance(error, CliProviderError) and error.code == "authentication_failed":
                raise CliRuntimeError(grok_login_reason(cli_path, env), code="runtime_unavailable") from None
            raise CliRuntimeError("Grok Build 无法建立或恢复 ACP 会话", code="runtime_unavailable") from None
        except (OSError, TimeoutError, GrokDisconnected):
            raise CliRuntimeError("无法连接或初始化 Grok Build", code="runtime_unavailable") from None

    async def _configure(self, rpc: GrokRpc, response: dict[str, Any]) -> None:
        options = response.get("configOptions") or []
        model = self._startup.model_name
        current = (response.get("models") or {}).get("currentModelId") or self._current(options, "model")
        if model and current != model:
            selected = await rpc.request("session/set_config_option", {
                "sessionId": self._session_id, "configId": "model", "value": model,
            })
            options = selected.get("configOptions") or []
            if self._current(options, "model") != model:
                raise CliRuntimeError("Grok Build 未选中配置的模型", code="runtime_unavailable")
        effort = reasoning_effort(self._startup.model_params.get("reasoning_effort"), options)
        if effort and self._current(options, "reasoning_effort") != effort:
            selected = await rpc.request("session/set_config_option", {
                "sessionId": self._session_id, "configId": "reasoning_effort", "value": effort,
            })
            if self._current(selected.get("configOptions") or [], "reasoning_effort") != effort:
                raise CliRuntimeError("Grok Build 未选中配置的思考档位", code="runtime_unavailable")

    @staticmethod
    def _current(options: list[dict[str, Any]], key: str) -> str | None:
        return next((item.get("currentValue") for item in options if item.get("id") == key), None)

    async def _check_bridge(self, rpc: GrokRpc) -> None:
        async with asyncio.timeout(GROK_CLI_TIMEOUT):
            while True:
                response = await rpc.request("_x.ai/mcp/list", {"sessionId": self._session_id})
                inventory = response.get("result") or {}
                active = [item for item in inventory.get("servers", []) if item.get("session", {}).get("enabled")]
                if any(item.get("name") != self._bridge_name for item in active):
                    raise CliRuntimeError("Grok Build 检测到额外启用的 MCP", code="runtime_unavailable")
                if inventory.get("sessionMcpResolved") is True:
                    if len(active) == 1 and active[0]["session"].get("status") == "ready":
                        return
                    raise CliRuntimeError("Grok Build 未连接 DF 工具桥", code="runtime_unavailable")
                await asyncio.sleep(0.1)

    async def _read_usage(self, rpc: GrokRpc) -> dict[str, int]:
        try:
            response = await rpc.request("_x.ai/session/usage", {"sessionId": self._session_id}, timeout=2)
        except (GrokRpcError, GrokDisconnected, TimeoutError):
            return {}
        return usage_tokens(response.get("usage") or {})

    def _report_disconnected(self) -> None:
        if not self._disconnect_reported:
            self._disconnect_reported = True
            self._host.report_connected(False)

    async def _accept_update(self, params: dict[str, Any]) -> None:
        update = params.get("update") or {}
        if params.get("sessionId") != self._session_id or await accept_title_update(self._host, update):
            return
        turn = self._turn
        if turn is not None and turn.prompt_pending:
            await turn.remember_id(params)
            await turn.accept(update, self._bridge_name)

    async def _connection(self) -> GrokRpc:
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
        task = self._close_task
        if task is None or (task.done() and (self._rpc is not None or self._opening is not None)):
            self._report_disconnected()
            task = self._close_task = asyncio.create_task(self._disconnect())
        await asyncio.shield(task)

    async def interrupt(self) -> None:
        turn, rpc = self._turn, self._rpc
        if turn is None:
            return
        turn.interrupt_requested = True
        if turn.prompt_pending and not turn.interrupt_sent and rpc is not None and rpc.alive:
            turn.interrupt_sent = True
            try:
                async with asyncio.timeout(GROK_CLI_TIMEOUT):
                    await rpc.notify("session/cancel", {"sessionId": self._session_id})
            except GrokDisconnected:
                pass
            except TimeoutError:
                raise CliRuntimeError("Grok Build 打断请求发送超时") from None

    async def run_turn(self, content: str) -> str:
        if self._turn is not None:
            raise CliRuntimeError("Grok Build 会话已有正在执行的轮次")
        turn = self._turn = GrokTurn(self._host)
        try:
            rpc = await self._connection()
            if turn.interrupt_requested or self._host.abort_requested():
                return ""
            turn.prompt_pending = True
            response = await rpc.request("session/prompt", {
                "sessionId": self._session_id, "prompt": [{"type": "text", "text": content}],
            }, timeout=None)
            turn.prompt_pending = False
            await turn.remember_id(response)
            await turn.flush()
            usage = await self._read_usage(rpc)
            delta = {
                key: value - self._usage[key] for key, value in usage.items()
                if key in self._usage and value >= self._usage[key]
            }
            self._usage = usage
            tokens = usage_tokens(response.get("usage") or {}) or turn.tokens or delta
            if any(tokens.values()):
                await self._host.record_usage(tokens)
            return "".join(turn.text)
        except GrokRpcError as exc:
            await self.close()
            raise grok_failure(exc.error) from None
        except GrokDisconnected:
            await self.close()
            raise CliRuntimeError("Grok Build 在本轮结束前断开") from None
        except (asyncio.CancelledError, CliRuntimeError):
            await self.close()
            raise
        except Exception:
            await self.close()
            raise CliRuntimeError("Grok Build 本轮执行异常") from None
        finally:
            self._turn = None
