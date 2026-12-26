from __future__ import annotations

import asyncio
import json

import pytest
from determinflow_plugin_browser.backend import osutil, relay
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus


def test_relay_answers_raising_commands_and_passes_the_rest() -> None:
    received = []

    async def chrome(connection):
        async for message in connection:
            received.append(message)
            if message == "drop":
                await connection.close()
            else:
                await connection.send(message)

    async def scenario():
        async with serve(chrome, "127.0.0.1", 0) as upstream:
            endpoint = f"ws://127.0.0.1:{upstream.sockets[0].getsockname()[1]}/devtools/browser/secret"
            async with relay.start_server(endpoint) as server:
                base = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                url = f"{base}/devtools/browser/secret"
                async with connect(url, proxy=None) as suite:
                    for method in ("Target.activateTarget", "Page.bringToFront"):
                        await suite.send(json.dumps({"id": 7, "sessionId": "S", "method": method}))
                        assert json.loads(await suite.recv()) == {"id": 7, "sessionId": "S", "result": {}}
                    assert received == []
                    await suite.send(json.dumps({"id": 8, "method": "Target.createTarget", "params": {"url": "about:blank"}}))
                    assert json.loads(await suite.recv())["params"] == {"url": "about:blank", "background": True}
                    # Unchanged to the byte, also when a page's text only mentions a command.
                    for message in ('{"id": 9,  "method":"Page.navigate"}', b"\x00frame",
                                    '{"id":10,"method":"Input.insertText","params":{"text":"Page.bringToFront"}}'):
                        await suite.send(message)
                        assert await suite.recv() == message
                    await suite.send("drop")
                    with pytest.raises(ConnectionClosed):
                        await suite.recv()
                async with connect(url, proxy=None) as suite:
                    await suite.send("again")
                    assert await suite.recv() == "again"
                for address, options in ((url, {"origin": "http://127.0.0.1"}), (f"{base}/other", {})):
                    with pytest.raises(InvalidStatus):
                        await connect(address, proxy=None, **options)
    asyncio.run(asyncio.wait_for(scenario(), 20))


def test_focus_returns_only_after_the_page_took_it(monkeypatch) -> None:
    front, activated = [], []
    monkeypatch.setattr(osutil, "front", lambda: (front[0], front.pop(0) * 10))
    monkeypatch.setattr(osutil, "activate", activated.append)

    async def popup(*fronts):
        front[:] = fronts
        keeper = relay.FocusKeeper(chrome_pid=5)
        await keeper.before_input()
        await keeper.after_popup()

    asyncio.run(popup(9, 9, 5))
    assert activated == [90]
    asyncio.run(popup(5))  # The user was already in this Chrome.
    assert activated == [90]


def test_watchdog_closes_everything_when_the_backend_is_gone(monkeypatch) -> None:
    order = []
    monkeypatch.setattr(relay.cdp, "command", lambda _, method: order.append(method))
    monkeypatch.setattr(osutil, "wait_for_exit", lambda pid, _: order.append(pid))
    monkeypatch.setattr(relay.subprocess, "run", lambda command, **_: order.append(" ".join(command)))
    relay.shut_down(5, "ws://x", "suite")
    assert order == ["Browser.close", 5, "suite dashboard stop", "suite close"]
