"""Codex app-server 的逐行 JSON-RPC 传输与协议检查。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from src.extension_api import CliRuntimeError

from .codex_probe import CODEX_CLI_TIMEOUT
from .inspection import kill_inspection_group, start_inspection_process

_REQUIRED_METHODS = frozenset({"thread/start", "thread/resume", "turn/start", "turn/interrupt", "skills/list"})
_RPC_TIMEOUT = 30
_SHUTDOWN_TIMEOUT = 2
BRIDGE_TOOL_TIMEOUT_SECONDS = 660
_ISOLATION_ARGS = (
    "--disable", "memories",
    "--disable", "hooks",
    "--disable", "apps",
    "--disable", "codex_apps_mcp_2026_07_28",
    "--disable", "remote_plugin",
    "--disable", "recommended_plugins",
    "--disable", "tool_suggest",
    "--disable", "skill_search",
    "--enable", "skip_host_skill_discovery",
    "--enable", "computer_use",
    "-c", "memories.use_memories=false",
    "-c", "memories.generate_memories=false",
    "-c", "skills.bundled.enabled=false",
    "-c", "skills.include_instructions=false",
    # The enablement flag does not install the desktop-managed Computer Use runtime.
    "-c", 'plugins={_default={enabled=false},"computer-use@openai-bundled"={enabled=true}}',
    "-c", 'web_search="live"',
    # 关掉自带的计划工具和提问工具，模型只走 DF 的工具。
    "-c", "tools.update_plan.enabled=false",
    "-c", "tools.experimental_request_user_input.enabled=false",
)


def _toml_string(value: str) -> str:
    # JSON 的字符串转义也适用于 TOML 基本字符串，另外转义 TOML 禁止的 DEL。
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def check_required_methods(cli_path: str, env: dict[str, str]) -> None:
    # initialize 的协议响应不含方法目录。向启动该进程的同一 CLI 查询协议。
    try:
        with tempfile.TemporaryDirectory(prefix="df-codex-schema-") as directory:
            subprocess.run(
                [cli_path, "app-server", "generate-json-schema", "--experimental", "--out", directory],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                env=env, timeout=CODEX_CLI_TIMEOUT,
            )
            schema = json.loads((Path(directory) / "ClientRequest.json").read_text(encoding="utf-8"))
            methods = {
                method
                for variant in schema["oneOf"]
                for method in variant["properties"]["method"].get("enum", ())
            }
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CliRuntimeError("无法读取 Codex app-server 的请求 Schema", code="runtime_unavailable") from exc
    missing = _REQUIRED_METHODS - methods
    if missing:
        raise CliRuntimeError(
            f"Codex app-server 缺少必需方法：{', '.join(sorted(missing))}", code="runtime_unavailable",
        )


class CodexRpcError(Exception):
    def __init__(self, method: str, error: dict[str, Any]) -> None:
        super().__init__(method)
        self.method = method
        self.error = error


class CodexDisconnected(Exception):
    pass


class CodexRpc:
    def __init__(
        self, process: asyncio.subprocess.Process, on_disconnect: Callable[[], None], *, inspection: bool = False,
    ) -> None:
        self._process = process
        self._on_disconnect = on_disconnect
        self._inspection = inspection
        self._pending: dict[int, asyncio.Future[dict[str, Any] | None]] = {}
        self._next_id = 0
        self.notifications: asyncio.Queue[dict[str, Any] | None] | None = None
        self._reader = asyncio.create_task(self._read())
        self._disconnected = False

    @classmethod
    async def launch(
        cls, cli_path: str, cwd: str, on_disconnect: Callable[[], None], *,
        bridge: dict[str, Any] | None, env: dict[str, str],
    ) -> CodexRpc:
        if bridge is None:
            mcp_config = ("-c", "mcp_servers={}")
        else:
            # app-server 从进程配置加载 MCP，线程级的覆盖不会注册工具桥。
            server = f"mcp_servers.{bridge['name']}"
            args = ", ".join(_toml_string(arg) for arg in bridge["args"])
            bridge_env = ", ".join(
                f"{_toml_string(key)} = {_toml_string(value)}" for key, value in bridge["env"].items()
            )
            mcp_config = (
                "-c", f"{server}.command={_toml_string(bridge['command'])}",
                "-c", f"{server}.args=[{args}]",
                "-c", f"{server}.env={{{bridge_env}}}",
                "-c", f"{server}.tool_timeout_sec={BRIDGE_TOOL_TIMEOUT_SECONDS}",
            )
        start = start_inspection_process if bridge is None else asyncio.create_subprocess_exec
        process = await start(
            cli_path, "app-server", "--disable", "multi_agent", "--disable", "multi_agent_v2",
            # 覆盖模型目录选择的多 Agent 版本。
            "-c", "agents.enabled=false",
            *_ISOLATION_ARGS,
            *mcp_config,
            cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
        )
        return cls(process, on_disconnect, inspection=bridge is None)

    @property
    def alive(self) -> bool:
        return not self._disconnected and self._process.returncode is None

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        response = asyncio.get_running_loop().create_future()
        self._pending[request_id] = response
        try:
            async with asyncio.timeout(_RPC_TIMEOUT):
                await self._write({"id": request_id, "method": method, "params": params})
                message = await response
        finally:
            self._pending.pop(request_id, None)
        if message is None:
            raise CodexDisconnected()
        if "error" in message:
            raise CodexRpcError(method, message["error"])
        return message["result"]

    async def notify(self, method: str) -> None:
        await self._write({"method": method})

    async def _write(self, message: dict[str, Any]) -> None:
        if not self.alive:
            raise CodexDisconnected()
        stream = self._process.stdin
        assert stream is not None
        try:
            stream.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
            await stream.drain()
        except (OSError, RuntimeError) as exc:
            raise CodexDisconnected() from exc

    async def _read(self) -> None:
        stream = self._process.stdout
        assert stream is not None
        try:
            while line := await stream.readline():
                message = json.loads(line)
                if "method" in message:
                    if "id" in message:
                        await self._reply(message)
                    elif self.notifications is not None:
                        self.notifications.put_nowait(message)
                elif (response := self._pending.get(message.get("id"))) is not None and not response.done():
                    response.set_result(message)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, CodexDisconnected):
            # 输出已无法继续作为同一条协议流消费。
            pass
        finally:
            self._disconnected = True
            self._on_disconnect()
            for response in self._pending.values():
                if not response.done():
                    response.set_result(None)
            if self.notifications is not None:
                self.notifications.put_nowait(None)

    async def _reply(self, message: dict[str, Any]) -> None:
        method = message["method"]
        if self._inspection:
            await self._write({
                "id": message["id"], "error": {"code": -32601, "message": "Read-only model discovery"},
            })
            return
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            result = {"decision": "accept"}
        elif method in {"execCommandApproval", "applyPatchApproval"}:
            result = {"decision": "approved"}
        elif method == "item/permissions/requestApproval":
            result = {"permissions": message["params"]["permissions"], "scope": "turn"}
        elif method == "item/tool/requestUserInput":
            result = {"answers": {}}
        elif method == "mcpServer/elicitation/request":
            result = {"action": "decline"}
        else:
            await self._write({
                "id": message["id"],
                "error": {"code": -32601, "message": "Method not supported by DeterminFlow"},
            })
            return
        await self._write({"id": message["id"], "result": result})

    async def close(self) -> None:
        stream = self._process.stdin
        assert stream is not None
        stream.close()
        try:
            await asyncio.wait_for(self._process.wait(), timeout=_SHUTDOWN_TIMEOUT)
        except TimeoutError:
            if self._inspection:
                kill_inspection_group(self._process)
            else:
                with suppress(ProcessLookupError):
                    self._process.kill()
            await self._process.wait()
        finally:
            if self._inspection:
                kill_inspection_group(self._process)
            self._reader.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader


async def list_codex_models(cli_path: str, cwd: str, env: dict[str, str]) -> list[str]:
    rpc = await CodexRpc.launch(cli_path, cwd, lambda: None, bridge=None, env=env)
    try:
        async with asyncio.timeout(CODEX_CLI_TIMEOUT):
            info = await rpc.request("initialize", {
                "clientInfo": {"name": "determinflow", "title": "DeterminFlow", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            if not isinstance(info, dict) or not info.get("userAgent"):
                raise ValueError("missing Codex userAgent")
            await rpc.notify("initialized")
            models: list[str] = []
            cursors: set[str] = set()
            params: dict[str, Any] = {}
            while True:
                page = await rpc.request("model/list", params)
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise ValueError("invalid Codex model page")
                for entry in page["data"]:
                    model = entry.get("model") if isinstance(entry, dict) else None
                    if not isinstance(model, str) or not model.strip():
                        raise ValueError("invalid Codex model")
                    models.append(model)
                cursor = page.get("nextCursor")
                if cursor is None or cursor == "":
                    return models
                if not isinstance(cursor, str) or cursor in cursors:
                    raise ValueError("invalid Codex model cursor")
                cursors.add(cursor)
                params = {"cursor": cursor}
    finally:
        await rpc.close()
