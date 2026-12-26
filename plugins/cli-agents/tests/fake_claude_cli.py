#!/usr/bin/env python3
"""回放 stream-json 的假 `claude` CLI，只供 CLI 委托运行时测试使用。

不调用任何真实订阅。场景由 FAKE_CLAUDE_SCENARIO_FILE 指定的文件内容决定，
每收到一条用户消息重新读取；argv、cwd 与关键环境变量追加写入
FAKE_CLAUDE_ARGV_FILE，供测试断言启动配置与 --resume。
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import uuid
from pathlib import Path

VERSION = "2.1.286 (Claude Code)"


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _record_launch(argv: list[str]) -> None:
    path = os.environ.get("FAKE_CLAUDE_ARGV_FILE")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "argv": argv,
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "env": {
                key: os.environ.get(key)
                for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "FAKE_CLAUDE_INHERITED")
            },
        }) + "\n")


def _scenario() -> str:
    path = os.environ.get("FAKE_CLAUDE_SCENARIO_FILE")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip() or "basic"
    return os.environ.get("FAKE_CLAUDE_SCENARIO", "basic")


def _session_id(argv: list[str]) -> str:
    for item in argv:
        if item.startswith("--session-id="):
            return item.split("=", 1)[1]
        if item.startswith("--resume="):
            return item.split("=", 1)[1]
    return str(uuid.uuid4())


class FakeClaude:
    def __init__(self, argv: list[str]) -> None:
        self.argv = argv
        self.session_id = _session_id(argv)
        self.model = "claude-fake"
        for index, item in enumerate(argv):
            if item == "--model" and index + 1 < len(argv):
                self.model = argv[index + 1]
        self.partial = "--include-partial-messages" in argv
        self.inbox: queue.Queue[dict | None] = queue.Queue()
        self.interrupted = threading.Event()

    # ---- stdin
    def _reader(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = message.get("type")
            if kind == "control_request":
                self._handle_control(message)
            else:
                self.inbox.put(message)
        self.inbox.put(None)

    def _handle_control(self, message: dict) -> None:
        request_id = message.get("request_id")
        subtype = (message.get("request") or {}).get("subtype")
        if subtype == "interrupt":
            self.interrupted.set()
            response: dict = {}
        elif subtype == "initialize":
            response = {"commands": [], "output_style": "default"}
        elif subtype == "generate_session_title":
            # 未登录或生成失败时真实 CLI 返回 null。
            titled = message["request"]["persist"] is True and "没有名称" not in message["request"]["description"]
            response = {"title": f"关于{message['request']['description']}" if titled else None}
        else:
            response = {}
        _emit({"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": response,
        }})

    # ---- helpers
    def _base(self) -> dict:
        return {"session_id": self.session_id, "uuid": str(uuid.uuid4())}

    def init(self) -> None:
        _emit({"type": "system", "subtype": "init", "model": self.model, "cwd": os.getcwd(),
               "tools": [], "mcp_servers": [{"name": "determinflow", "status": "connected"}],
               "permissionMode": "bypassPermissions", **self._base()})

    def stream(self, event: dict) -> None:
        if self.partial:
            _emit({"type": "stream_event", "event": event, "parent_tool_use_id": None, **self._base()})

    def assistant(self, content: list[dict], usage: dict | None = None) -> None:
        _emit({"type": "assistant", "parent_tool_use_id": None, "message": {
            "id": f"msg_{uuid.uuid4().hex[:8]}", "role": "assistant", "model": self.model,
            "content": content, "stop_reason": "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn",
            "usage": usage or {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 100,
                               "cache_creation_input_tokens": 0},
        }, **self._base()})

    def tool_result(self, tool_use_id: str, text: str | list[dict], is_error: bool = False) -> None:
        _emit({"type": "user", "parent_tool_use_id": None, "message": {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_use_id,
                                         "content": text, "is_error": is_error}],
        }, **self._base()})

    def result(self, text: str, *, subtype: str = "success", is_error: bool = False, errors=None,
               api_error_status: int | None = None) -> None:
        payload = {"type": "result", "subtype": subtype, "duration_ms": 5, "duration_api_ms": 3,
                   "is_error": is_error, "num_turns": 1, "result": text, "total_cost_usd": 0.0,
                   "usage": {"input_tokens": 120, "output_tokens": 30}, "errors": errors or [],
                   **self._base()}
        if api_error_status is not None:
            payload["api_error_status"] = api_error_status
        _emit(payload)

    # ---- scenarios
    def run_turn(self, prompt: str) -> None:
        scenario = _scenario()
        self.init()
        if scenario == "crash":
            self.stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
            self.stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "半截"}})
            sys.stdout.flush()
            os._exit(3)
        if scenario == "max_turns":
            self.assistant([{"type": "text", "text": "还没做完"}])
            self.result("", subtype="error_max_turns", is_error=True, errors=["max turns reached"])
            return
        if scenario == "auth_failed":
            _emit({"type": "assistant", "parent_tool_use_id": None, "error": "authentication_failed", "message": {
                "id": "msg_auth", "role": "assistant", "model": self.model,
                "content": [{"type": "text", "text": "Failed to authenticate. API Error: 401 OAuth access token has been revoked."}],
            }, **self._base()})
            self.result("Failed to authenticate. API Error: 401 OAuth access token has been revoked.",
                        is_error=True, api_error_status=401)
            return
        if scenario == "ratelimit":
            _emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1900000000,
                   "rateLimitType": "five_hour"}, **self._base()})
            self.result("", subtype="success", is_error=True, errors=["rate limit"])
            return
        if scenario == "rate_limit_status_only":
            _emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}, **self._base()})
        if scenario == "rate_limit_warning":
            _emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed",
                   "resetsAt": 1900000000, "rateLimitType": "five_hour"}, **self._base()})
            _emit({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning",
                   "resetsAt": 1900000000, "rateLimitType": "five_hour", "ignored": "厂商原文"}, **self._base()})
        if scenario == "interrupt":
            self.stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
            for index in range(200):
                if self.interrupted.is_set():
                    break
                self.stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": f"片段{index} "}})
                time.sleep(0.05)
            self.assistant([{"type": "text", "text": "已被打断"}])
            self.result("已被打断")
            return
        if scenario == "tool-image":
            self.assistant([{"type": "tool_use", "id": "call-1", "name": "mcp__determinflow__browser_screenshot", "input": {}}])
            fixture = Path(__file__).with_name("fixtures") / "tool-images" / "claude.jsonl"
            block = json.loads(fixture.read_text(encoding="utf-8"))
            self.tool_result(block["tool_use_id"], block["content"], block["is_error"])
            self.result("完成")
            return
        # basic：思考 + 正文 + DF 桥工具调用 + 结果 + 最终正文
        self.stream({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}})
        self.stream({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "先想想"}})
        self.stream({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}})
        self.stream({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "收到："}})
        self.stream({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": prompt[:20]}})
        self.stream({"type": "content_block_start", "index": 2, "content_block": {
            "type": "tool_use", "id": "toolu_send", "name": "mcp__determinflow__send_message", "input": {}}})
        self.stream({"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta",
                     "partial_json": '{"session_id": "parent", "content": "进度"}'}})
        self.stream({"type": "message_stop"})
        self.assistant([
            {"type": "thinking", "thinking": "先想想", "signature": "sig"},
            {"type": "text", "text": f"收到：{prompt[:20]}"},
            {"type": "tool_use", "id": "toolu_send", "name": "mcp__determinflow__send_message",
             "input": {"session_id": "parent", "content": "进度"}},
        ])
        self.tool_result("toolu_send", '{"success": true}')
        self.stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        self.stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "完成"}})
        self.assistant([{"type": "text", "text": "完成"}], usage={"input_tokens": 200, "output_tokens": 10})
        self.result("完成")

    def serve(self) -> None:
        threading.Thread(target=self._reader, daemon=True).start()
        while True:
            message = self.inbox.get()
            if message is None:
                return
            if message.get("type") != "user":
                continue
            content = (message.get("message") or {}).get("content")
            prompt = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
            self.run_turn(prompt)


def main(argv: list[str]) -> int:
    if argv[:1] == ["-v"] or argv[:1] == ["--version"]:
        print(VERSION)
        return 0
    _record_launch(argv)
    if argv == ["auth", "status", "--json"]:
        if _scenario() == "auth-error":
            sys.stderr.write("vendor-private-error")
            return 2
        if _scenario() == "malformed-auth":
            _emit({"loggedIn": "false"})
            return 0
        if _scenario() == "not-logged-in":
            sys.stderr.write("vendor-private-error")
            _emit({"loggedIn": False})
            return 1
        _emit({"loggedIn": True, "authMethod": "claude.ai"})
        return 0
    FakeClaude(argv).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
