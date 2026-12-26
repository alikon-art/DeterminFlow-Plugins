"""One command on Chrome's own debugging endpoint. Also imported by the standalone relay."""

from __future__ import annotations

import json
from typing import Any

from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect


def command(endpoint: str, method: str, **params: Any) -> dict:
    with connect(endpoint, proxy=None, max_size=None, open_timeout=5, close_timeout=1) as socket:
        socket.send(json.dumps({"id": 1, "method": method, "params": params}))
        while True:
            try:
                reply = json.loads(socket.recv(10))
            except ConnectionClosed:
                if method == "Browser.close":
                    return {}
                raise
            if reply.get("id") == 1:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error'].get('message')}")
                return reply["result"]
