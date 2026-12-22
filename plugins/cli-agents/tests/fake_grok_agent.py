#!/usr/bin/env python3
"""Fake Grok Build executable with a wire transcript shared across process restarts."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def record(message):
    with Path(os.environ["DF_TEST_GROK_TRANSCRIPT"]).open("a") as file:
        file.write(json.dumps(message) + "\n")


def send(**message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def update(session_id, **payload):
    send(method="session/update", params={"sessionId": session_id, "update": payload})


def options(effort="low"):
    return [{"id": "reasoning_effort", "currentValue": effort, "options": [
        {"value": "low"}, {"value": "medium"}, {"value": "high"},
    ]}]


def agent():
    session_id = "grok-session"
    prompt_id = None
    usage = {"inputTokens": 100, "outputTokens": 50, "cachedReadTokens": 0, "reasoningTokens": 0}
    record({
        "argv": sys.argv[1:], "env": {k: v for k, v in os.environ.items() if k.startswith(("GROK_", "XAI_"))},
        "cwd": os.getcwd(),
    })
    for line in sys.stdin:
        message = json.loads(line)
        record(message)
        method, request_id = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {
                "loadSession": not os.environ.get("DF_TEST_GROK_NO_LOAD"),
            }}
        elif method in ("session/new", "session/load"):
            result = {
                "models": {"currentModelId": "grok-4.7-build-fast"},
                "configOptions": options(),
                "_meta": {"sessionId": session_id},
            }
            if method == "session/new":
                result["sessionId"] = session_id
            else:
                update(session_id, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "history"})
        elif method == "session/set_config_option":
            result = {"configOptions": options(params["value"])}
        elif method == "_x.ai/mcp/list":
            result = {"result": {"servers": [{
                "name": "determinflow", "session": {"enabled": True, "status": "ready", "tools": [{"name": "ask_user"}]},
            }], "sessionMcpResolved": True}}
            if os.environ.get("DF_TEST_GROK_MCP_NOT_READY"):
                result["result"]["servers"][0]["session"]["status"] = "failed"
        elif method == "_x.ai/session/usage":
            result = {"usage": usage}
        elif method == "session/prompt":
            prompt_id = request_id
            text = params["prompt"][0]["text"]
            update(session_id, sessionUpdate="agent_thought_chunk", turnId=f"turn-{text}",
                   content={"type": "text", "text": "think"})
            if text == "crash":
                return
            if text == "cancel":
                continue
            send(id="permission", method="session/request_permission", params={"options": [
                {"kind": "reject_once", "optionId": "reject"},
                {"kind": "allow_once", "optionId": "approve"},
            ]})
            send(id="question", method="session/elicitation", params={})
            continue
        elif request_id == "question" and method is None:
            update(session_id, sessionUpdate="tool_call", toolCallId="call-1", title="Preparing tool", status="pending")
            update(session_id, sessionUpdate="tool_call_update", toolCallId="call-1", title="Run tool", status="in_progress",
                   rawInput={"tool_name": "determinflow__ask_user", "tool_input": {"question": "test"}})
            update(session_id, sessionUpdate="tool_call_update", toolCallId="call-1", status="completed",
                   content=[{"type": "content", "content": {"type": "text", "text": "answer"}}])
            for text in ("all ", "done"):
                update(session_id, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
            usage["inputTokens"] += 10
            usage["outputTokens"] += 3
            usage["cachedReadTokens"] += 2
            usage["reasoningTokens"] += 1
            send(id=prompt_id, result={"stopReason": "end_turn"})
            update(session_id, sessionUpdate="session_info_update", title="Session names")
            for method, kind in (("_x.ai/session/update", "session_summary_generated"),
                                 ("_x.ai/session_notification", "turn_completed")):
                send(method=method, params={"sessionId": session_id, "update": {
                    "sessionUpdate": kind, "session_summary": f"{kind} name",
                }})
            continue
        elif method == "session/cancel":
            send(id=prompt_id, result={"stopReason": "cancelled"})
            continue
        elif method is None:
            continue
        else:
            send(id=request_id, error={"code": -32601, "message": "Method not found"})
            continue
        send(id=request_id, result=result)


def _agent_command(argv: list[str]) -> bool:
    # 真实 grok 把 --no-plan 和 --disallowed-tools 放在 agent 子命令前面。
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "agent":
            return True
        if item == "--no-plan":
            index += 1
            continue
        if item == "--disallowed-tools" and index + 1 < len(argv):
            index += 2
            continue
        return False
    return False


if sys.argv[1:] == ["--version"]:
    sys.stdout.write(os.environ.get("DF_TEST_GROK_VERSION", "grok 1.0.62 (1474f9cbdd91)") + "\n")
elif sys.argv[1:] == ["models"]:
    if os.environ.get("DF_TEST_GROK_MODELS_TRACE"):
        record({"argv": sys.argv[1:], "cwd": os.getcwd()})
    sys.stdout.write(os.environ.get("DF_TEST_GROK_AUTH", "You are logged in with fixture.") + "\n")
elif sys.argv[1:] == ["inspect", "--json"]:
    seen = {
        "skills": [], "agents": [], "hooks": [], "projectInstructions": [], "marketplaces": [],
        "plugins": [{"name": "bundled-extra"}], "mcpServers": [{"name": "project-mcp"}],
    }
    if os.environ.get("DF_TEST_GROK_NATIVE_HOOK"):
        seen["hooks"].append({"source": {"type": "user"}})
    sys.stdout.write(json.dumps(seen))
elif _agent_command(sys.argv[1:]):
    agent()
else:
    sys.exit(1)
