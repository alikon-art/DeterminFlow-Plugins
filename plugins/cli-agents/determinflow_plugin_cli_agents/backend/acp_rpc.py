"""Newline-delimited JSON-RPC transport for ACP subprocesses."""
from __future__ import annotations

import asyncio
import json
import os
import signal
from typing import Any, Awaitable, Callable

from .inspection import kill_inspection_group


class AcpDisconnected(RuntimeError):
    pass


class AcpRpcError(RuntimeError):
    def __init__(self, error: dict[str, Any]) -> None:
        self.error = error


_SHUTDOWN_TIMEOUT = 2
_STDERR_DRAIN_TIMEOUT = 0.05


class AcpRpc:
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        on_disconnect: Callable[[], None],
        on_notification: Callable[[str, dict[str, Any]], Awaitable[None]],
        on_request: Callable[[str, dict[str, Any]], dict[str, Any]],
        *,
        line_error: Callable[[bytes], Exception | None] | None = None,
        process_group: bool = False,
        inspection: bool = False,
    ) -> None:
        self._process = process
        self._on_disconnect = on_disconnect
        self._on_notification = on_notification
        self._on_request = on_request
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._line_error = line_error
        self._process_group = process_group
        self._inspection = inspection
        self._failure: Exception | None = None
        self._closing: asyncio.Task[None] | None = None
        self._reader = asyncio.create_task(self._read())
        self._stderr_reader = (
            asyncio.create_task(self._read_stderr(process.stderr))
            if line_error is not None and process.stderr is not None else None
        )

    @property
    def alive(self) -> bool:
        return self._failure is None and self._process.returncode is None and not self._reader.done()

    @property
    def request_pending(self) -> bool:
        return any(not future.done() for future in self._pending.values())

    async def _send(self, message: dict[str, Any]) -> None:
        if self._failure is not None:
            raise self._failure
        writer = self._process.stdin
        if writer is None or writer.is_closing():
            raise AcpDisconnected()
        try:
            writer.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            await writer.drain()
        except OSError:
            raise AcpDisconnected() from None

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"method": method, "params": params})

    async def request(
        self, method: str, params: dict[str, Any], *, timeout: float | None = 15,
    ) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        future = self._pending[request_id] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": request_id, "method": method, "params": params})
                return await future
        finally:
            self._pending.pop(request_id, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def _read(self) -> None:
        stdout = self._process.stdout
        assert stdout is not None
        try:
            while line := await stdout.readline():
                if self._handle_line(line):
                    return
                message = json.loads(line)
                if "method" in message:
                    await self._accept(message)
                    continue
                future = self._pending.get(message.get("id"))
                if future is None or future.done():
                    continue
                if "error" in message:
                    future.set_exception(AcpRpcError(message["error"]))
                elif isinstance(message.get("result"), dict):
                    future.set_result(message["result"])
                else:
                    future.set_exception(AcpDisconnected())
        finally:
            try:
                # Both pipes can become readable when a child prints a sign-in line
                # to stderr and exits. Give its reader the chance to classify it.
                if self._failure is None and self._closing is None and self._stderr_reader is not None:
                    await asyncio.wait({self._stderr_reader}, timeout=_STDERR_DRAIN_TIMEOUT)
            finally:
                self._fail(AcpDisconnected())

    def _fail(self, error: Exception) -> None:
        if self._failure is not None:
            return
        self._failure = error
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._on_disconnect()

    def _handle_line(self, line: bytes) -> bool:
        error = self._line_error(line) if self._line_error is not None else None
        if error is None:
            return False
        self._fail(error)
        self._start_close()
        return True

    async def _read_stderr(self, stderr: asyncio.StreamReader) -> None:
        while line := await stderr.readline():
            if self._handle_line(line):
                return

    async def _accept(self, message: dict[str, Any]) -> None:
        method, params = message["method"], message.get("params") or {}
        if "id" in message:
            await self._send({"id": message["id"], **self._on_request(method, params)})
        else:
            await self._on_notification(method, params)

    def _start_close(self) -> asyncio.Task[None]:
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
        return self._closing

    async def close(self) -> None:
        await asyncio.shield(self._start_close())

    def _signal(self, sig: signal.Signals) -> None:
        process = self._process
        try:
            if self._inspection or (self._process_group and os.getpgid(process.pid) == process.pid):
                os.killpg(process.pid, sig)
            elif sig == signal.SIGTERM:
                process.terminate()
            else:
                process.kill()
        except ProcessLookupError:
            pass

    async def _close(self) -> None:
        process = self._process
        if process.stdin is not None:
            process.stdin.close()
        try:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    await asyncio.wait_for(process.wait(), timeout=_SHUTDOWN_TIMEOUT)
                    return
                except TimeoutError:
                    self._signal(sig)
            await process.wait()
        finally:
            if self._inspection:
                kill_inspection_group(process)
            readers = [self._reader]
            if self._stderr_reader is not None:
                readers.append(self._stderr_reader)
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
