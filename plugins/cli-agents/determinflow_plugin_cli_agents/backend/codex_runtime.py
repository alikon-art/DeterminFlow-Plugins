"""通过 app-server 执行 Codex 会话，持久状态交给 Core 宿主。"""
from __future__ import annotations

import asyncio
import os
from typing import Any

from src.extension_api import CliProviderError, CliRuntimeError, SessionRuntimeHost, SessionRuntimeStart

from .cli_home import CliProviderIdError, cli_home_env
from .codex_probe import check_codex_version
from .codex_rpc import CodexDisconnected, CodexRpc, CodexRpcError, check_required_methods
from .codex_turn import CodexTurn, codex_failure, reasoning_effort
from .session_title import report_title


def _user_skill_rules(inventory: Any) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    try:
        entries = inventory["data"]
        if not isinstance(entries, list):
            raise TypeError
        for entry in entries:
            skills = entry["skills"]
            if not isinstance(skills, list):
                raise TypeError
            for skill in skills:
                path, scope = skill["path"], skill["scope"]
                if not isinstance(path, str) or not path or not isinstance(scope, str) or not scope:
                    raise TypeError
                if scope == "user":
                    rules.append({"path": path, "enabled": False})
    except (KeyError, TypeError):
        raise CliRuntimeError("无法读取 Codex Skill 列表", code="runtime_unavailable") from None
    return rules


class CodexCliSessionRuntime:
    kind = "cli_codex"

    def __init__(self, host: SessionRuntimeHost, startup: SessionRuntimeStart) -> None:
        self._host = host
        self._startup = startup
        self._thread_id = startup.external_session_id
        self._bridge_name = ""
        self._rpc: CodexRpc | None = None
        self._opening: asyncio.Task[CodexRpc] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._turn: CodexTurn | None = None

    async def _open(self) -> CodexRpc:
        cli_path = self._startup.provider["cli_path"]
        try:
            home_env = await asyncio.to_thread(cli_home_env, "codex", self._startup.provider.get("provider_id"), create=True)
        except CliProviderIdError:
            raise
        except (OSError, RuntimeError, ValueError):
            raise CliRuntimeError("无法准备 Codex CLI 专用配置目录", code="runtime_unavailable") from None
        env = {**os.environ, **home_env}
        _, reason = await asyncio.to_thread(check_codex_version, cli_path, env)
        if reason:
            raise CliRuntimeError(reason, code="runtime_unavailable")

        bridge = self._host.bridge_launch()
        try:
            rpc = await CodexRpc.launch(
                cli_path, self._startup.workspace_path, lambda: self._host.report_connected(False),
                bridge=bridge, env=env,
            )
            self._rpc = rpc
            info = await rpc.request("initialize", {
                "clientInfo": {"name": "determinflow", "title": "DeterminFlow", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            if not isinstance(info, dict) or not info.get("userAgent"):
                raise CliRuntimeError("Codex app-server 握手响应缺少 userAgent", code="runtime_unavailable")
            await rpc.notify("initialized")
            await asyncio.to_thread(check_required_methods, cli_path, env)

            # Codex 0.172 still inventories ~/.agents/skills outside CODEX_HOME.
            inventory = await rpc.request("skills/list", {"cwds": [self._startup.workspace_path]})
            skill_rules = _user_skill_rules(inventory)
            self._bridge_name = bridge["name"]
            params: dict[str, Any] = {
                "cwd": self._startup.workspace_path,
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
                "developerInstructions": self._host.system_prompt()["text"],
                "model": self._startup.model_name or None,
            }
            if skill_rules:
                params["config"] = {"skills": {"config": skill_rules}}
            method = "thread/start"
            if self._thread_id:
                method = "thread/resume"
                params.update(threadId=self._thread_id, excludeTurns=True)
            response = await rpc.request(method, params)
            thread = response.get("thread") or {}
            thread_id = thread.get("id")
            if not isinstance(thread_id, str) or not thread_id:
                raise CliRuntimeError("Codex app-server 未返回会话 ID", code="runtime_unavailable")
            if thread_id != self._thread_id:
                await self._host.remember_external_session_id(thread_id)
                self._thread_id = thread_id
            # Codex 不自动起名，只有用户在终端里改过名才有。
            await report_title(self._host, thread.get("name"))
            if not rpc.alive or (self._close_task is not None and not self._close_task.done()):
                raise CodexDisconnected()
            self._host.report_connected(True)
            return rpc
        except CodexRpcError as exc:
            if exc.method != "initialize":
                error = codex_failure(exc.error)
                if isinstance(error, CliProviderError):
                    raise error from None
            raise CliRuntimeError(
                f"Codex app-server 无法完成 {exc.method}", code="runtime_unavailable",
            ) from None
        except (OSError, TimeoutError, CodexDisconnected) as exc:
            raise CliRuntimeError("无法连接 Codex app-server", code="runtime_unavailable") from exc

    async def _ensure_connection(self) -> CodexRpc:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
        if self._rpc is not None:
            if self._rpc.alive:
                return self._rpc
            await self.close()
        opening = asyncio.create_task(self._open())
        self._opening = opening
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
            self._host.report_connected(False)
            task = self._close_task = asyncio.create_task(self._disconnect())
        await asyncio.shield(task)

    async def interrupt(self) -> None:
        if (turn := self._turn) is not None:
            turn.interrupt_requested = True
            await self._interrupt_if_requested(turn)

    async def _interrupt_if_requested(self, turn: CodexTurn) -> None:
        rpc = self._rpc
        if (turn.interrupt_sent or not turn.id or not rpc or not rpc.alive
                or not (turn.interrupt_requested or self._host.abort_requested())):
            return
        turn.interrupt_sent = True
        try:
            await rpc.request("turn/interrupt", {"threadId": self._thread_id, "turnId": turn.id})
        except CodexDisconnected:
            # 轮次的接收循环负责处理断开。
            pass
        except (CodexRpcError, TimeoutError) as exc:
            raise CliRuntimeError("Codex app-server 未确认打断请求") from exc

    async def run_turn(self, content: str) -> str:
        if self._turn is not None:
            raise CliRuntimeError("Codex 会话已有正在执行的轮次")
        turn = self._turn = CodexTurn(self._host)
        rpc = None
        start_request = None
        try:
            rpc = await self._ensure_connection()
            messages: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            rpc.notifications = messages
            params: dict[str, Any] = {
                "threadId": self._thread_id,
                "input": [{"type": "text", "text": content}],
            }
            effort = reasoning_effort(self._startup.model_params.get("reasoning_effort"))
            if effort is not None:
                params["effort"] = effort
            start_request = asyncio.create_task(rpc.request("turn/start", params))
            # 与请求响应并行消费通知。即使先收到 turn/started 后断线，也能记录厂商轮次 ID。
            response_ready: dict[str, Any] = {}
            start_request.add_done_callback(lambda _task: messages.put_nowait(response_ready))

            while (message := await messages.get()) is not None:
                if message is response_ready:
                    response = start_request.result()
                    response_id = (response.get("turn") or {}).get("id")
                    if not isinstance(response_id, str) or not response_id:
                        raise CliRuntimeError("Codex app-server 未返回厂商轮次 ID")
                    if turn.id and turn.id != response_id:
                        raise CliRuntimeError("Codex app-server 返回了不一致的厂商轮次 ID")
                    await turn.remember_id(response_id)
                    await self._interrupt_if_requested(turn)
                    continue
                method, event = message["method"], message.get("params") or {}
                if event.get("threadId", self._thread_id) != self._thread_id:
                    continue
                if method in ("turn/started", "turn/completed"):
                    event_turn = event["turn"]
                    if turn.id and event_turn["id"] != turn.id:
                        continue
                    if method == "turn/completed" and turn.id:
                        return await turn.finish(event_turn, self._bridge_name)
                    if method == "turn/started":
                        await turn.remember_id(event_turn["id"])
                elif event.get("turnId", turn.id) == turn.id:
                    await turn.accept(method, event, self._bridge_name)
                await self._interrupt_if_requested(turn)
            raise CodexDisconnected()
        except CodexRpcError as exc:
            await self.close()
            raise codex_failure(exc.error, turn.quota) from None
        except CodexDisconnected:
            await self.close()
            raise CliRuntimeError("Codex app-server 在本轮结束前断开") from None
        except (asyncio.CancelledError, CliRuntimeError):
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            raise CliRuntimeError("Codex app-server 本轮执行异常") from exc
        finally:
            if rpc is not None:
                rpc.notifications = None
            if start_request is not None:
                start_request.cancel()
                await asyncio.gather(start_request, return_exceptions=True)
            self._turn = None
