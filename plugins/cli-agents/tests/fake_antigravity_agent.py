#!/usr/bin/env python3
"""Offline ACP child for exercising Antigravity's stdio contract."""
from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

TRACE = Path(os.environ["DF_TEST_AGY_TRACE"])
SESSION = "antigravity-session"
URL = "https://example.invalid/oauth/authorization-fixture"


def trace(obj):
    with TRACE.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(obj) + "\n")


def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
    sys.stdout.flush()


def reply(request, result):
    send({"id": request["id"], "result": result})


def error(request, code, message):
    send({"id": request["id"], "error": {"code": code, "message": message}})


def update(kind, **fields):
    send({"method": "session/update", "params": {
        "sessionId": SESSION, "update": {"sessionUpdate": kind, **fields},
    }})


def permission(identity, tool, kinds, *, method="session/request_permission"):
    send({"id": identity, "method": method, "params": {
        "sessionId": SESSION, "toolCall": tool,
        "options": [{"kind": name, "optionId": f"option-{name}"} for name in kinds],
    }})


def auth(request, mode):
    if mode in ("stdout", "stderr", "stderr-exit"):
        stream = sys.stdout if mode == "stdout" else sys.stderr
        stream.write("Open the following link to authenticate the ACP server: " + URL + "\n")
        stream.flush()
        if mode == "stderr-exit":
            raise SystemExit(0)
    elif mode == "-32000":
        error(request, -32000, URL)
    elif mode == "no-browser":
        error(request, -32603, "No browser is available here: " + URL)
    elif mode == "unrelated":
        error(request, -32603, "Internal error")
    elif mode == "disconnect":
        raise SystemExit(0)
    else:
        reply(request, {})


def options(model, effort, *, initial=False):
    result = [{"id": "model", "currentValue": model}]
    if model != "orchestrator":
        values = ["low", "medium", "high", "xhigh"] if initial or model == "neon" else ["low", "medium", "high"]
        result.append({"id": "thought_level", "currentValue": effort, "options": [
            {"value": value} for value in values
        ]})
    return {"configOptions": result}


def normal_prompt(request):
    update("agent_thought_chunk", content={"type": "text", "text": "think"})
    update("tool_call", title="Run swarm", status="pending", toolCallId="native",
           rawInput={"action": "add"}, _meta={"antigravity": {"swarm": {"tool": "swarm", "action": "add"}}})
    update("tool_call_update", status="pending", toolCallId="native")
    permission("native", {
        "toolCallId": "native", "rawInput": {"brief": "short"},
        "_meta": {"antigravity": {"swarm": {"tool": "swarm"}}},
    }, ["allow_once", "reject_once"])
    permission("no-reject", {"toolCallId": "define", "title": "Running define_subagent"}, ["allow_once"])
    permission("interaction", {"toolCallId": "interaction_1", "title": "Run invoke_subagent"},
               ["allow_once", "reject_once"])
    permission("elicitation", {}, [], method="session/elicitation")
    permission("mcp-swarm", {"toolCallId": "mcp-swarm", "title": "Run swarm", "rawInput": {"action": "add"},
                             "_meta": {"is_mcp_tool_call": True}}, ["reject_once", "allow_once"])
    update("tool_call", status="pending", toolCallId="df-tool", title="Run mcp_determinflow_create_sub_session",
           rawInput={"task": "inspect", "toolSummary": "ignore this"})
    permission("df-tool", {"toolCallId": "df-tool"}, ["allow_always", "allow_once"])
    update("tool_call_update", status="completed", toolCallId="df-tool", rawOutput="receipt")
    update("agent_message_chunk", content={"type": "text", "text": "done"}, turnId="vendor-turn")
    reply(request, {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 3}})


def main():
    flags = {"BROWSER", "DISPLAY", "WAYLAND_DISPLAY", "GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT"}
    env = {name: value for name, value in os.environ.items() if name in flags or name.startswith(
        ("GEMINI_", "GOOGLE_", "AGY_", "DF_TEST_INHERITED", "SSH_CONNECTION", "PYTHONUNBUFFERED")
    )}
    trace({"launch": sys.argv[1:], "cwd": os.getcwd(), "env": env, "pid": os.getpid(), "pgid": os.getpgrp()})
    args = sys.argv[1:]
    if args[-1:] == ["--login"]:
        return
    hook = Path(env["GEMINI_HOME"]) / "config/hooks.json"
    trace({"has_hook_at_launch": hook.is_file()})
    mode = os.environ.get("DF_TEST_AGY_MODE")
    if mode == "ignore-eof":
        signal.signal(signal.SIGTERM, lambda *_: trace({"signal": "SIGTERM"}))
    model, effort, pending = "neon", "high", None
    for line in sys.stdin:
        request = json.loads(line)
        trace(request)
        match request.get("method"):
            case "initialize":
                info = {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.22"},
                    "authMethods": [{"id": "oauth-personal"}],
                    "agentCapabilities": {
                        "sessionCapabilities": {"resume": {}},
                        "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
                    },
                }
                for path, value in json.loads(os.environ.get("DF_TEST_AGY_HANDSHAKE", "{}")).items():
                    obj = info
                    *parents, key = path.split(".")
                    for parent in parents:
                        obj = obj[parent]
                    if value is None:
                        del obj[key]
                    else:
                        obj[key] = value
                reply(request, info)
            case "authenticate":
                auth(request, os.environ.get("DF_TEST_AGY_AUTH"))
            case "session/new":
                configured_models = os.environ.get("DF_TEST_AGY_MODELS")
                model_options = (json.loads(configured_models) if configured_models is not None
                                 else options(model, effort, initial=True))
                reply(request, {"sessionId": SESSION, **model_options})
            case "session/close":
                assert request["params"] == {"sessionId": SESSION}
                if mode == "close-unsupported":
                    error(request, -32601, "Method not found")
                elif mode == "close-disconnected":
                    return
                elif mode == "close-timeout":
                    continue
                else:
                    reply(request, {})
            case "session/resume":
                if mode == "resume-timeout":
                    continue
                if mode == "resume-error":
                    error(request, -32603, f"Failed to read session {SESSION}; retry, or load it with session/load")
                else:
                    response = options(model, effort, initial=True)
                    if mode != "resume-no-id":
                        response["sessionId"] = "wrong-session" if mode == "resume-different" else SESSION
                    reply(request, response)
            case "session/set_config_option":
                params = request["params"]
                if params["configId"] == "model":
                    model = params["value"]
                else:
                    effort = params["value"]
                    if model == "orchestrator" or (model != "neon" and effort == "xhigh"):
                        error(request, -32602, "level unavailable")
                        continue
                reply(request, options(model, effort))
            case "session/prompt":
                content = request["params"]["prompt"][-1]["text"]
                if content == "start-idle":
                    reply(request, {"stopReason": "end_turn"})
                    update("agent_message_chunk", content={"type": "text", "text": "unsolicited"})
                    permission("idle", {"toolCallId": "idle", "title": "/bin/pwd"}, ["allow_once", "reject_once"])
                elif content == "title-idle":
                    reply(request, {"stopReason": "end_turn"})
                    update("session_info_update", title="Why Binary Search Requires Sorted Arrays")
                elif content == "refusal":
                    reply(request, {"stopReason": "refusal"})
                elif content == "login-expired":
                    auth(request, "no-browser")
                elif content.startswith("hold"):
                    pending = request
                    update("agent_message_chunk", content={"type": "text", "text": "holding"})
                elif content == "normal":
                    normal_prompt(request)
                else:
                    reply(request, {"stopReason": "end_turn"})
            case "session/cancel":
                if pending and pending["params"]["prompt"][0]["text"] != "hold forever":
                    reply(pending, {"stopReason": "cancelled"})
                    pending = None
    if mode == "ignore-eof":
        trace({"stdin": "closed"})
        while True:
            signal.pause()


if __name__ == "__main__":
    main()
