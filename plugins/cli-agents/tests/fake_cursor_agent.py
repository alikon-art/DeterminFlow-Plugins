#!/usr/bin/env python3
"""Local Cursor ACP protocol fixture. It never connects to a vendor service."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SESSION_ID = "cursor-session"
TRACE = Path(os.environ["DF_TEST_CURSOR_TRACE"])
AUTH_REQUIRED = os.environ.get("DF_TEST_CURSOR_AUTH_REQUIRED") == "1"
LOGIN_STATUS = os.environ.get("DF_TEST_CURSOR_LOGIN", "authenticated")
CONFIG = {"mode": "agent", "model": "", "effort": "low", "context": "200k"}
PROMPT_ID = None


def log(frame):
    with TRACE.open("a", encoding="utf-8") as file:
        file.write(json.dumps(frame) + "\n")


def send(**frame):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **frame}) + "\n")
    sys.stdout.flush()


def update(session_update, session_id=SESSION_ID, **fields):
    send(method="session/update", params={
        "sessionId": session_id, "update": {"sessionUpdate": session_update, **fields},
    })


def content(text):
    return {"type": "text", "text": text}


def config_options():
    return [
        {"id": "mode", "category": "mode", "currentValue": CONFIG["mode"]},
        {"id": "model", "category": "model", "currentValue": CONFIG["model"]},
        {"id": "context", "category": "model_config", "currentValue": CONFIG["context"]},
        {
            "id": "effort", "category": "thought_level", "currentValue": CONFIG["effort"],
            "options": [{"value": value} for value in ("low", "medium", "high")],
        },
    ]


def normal_turn(request_id):
    update("agent_thought_chunk", content=content("think"), _meta={"turnId": "turn-1"})
    send(id="approval", method="session/request_permission", params={
        "options": [{"kind": "allow_always", "optionId": "always"}, {"kind": "allow_once", "optionId": "once"}],
    })
    send(id="question", method="cursor/ask_question", params={})
    update("tool_call", toolCallId="df-tool", title="determinflow: check_main_progress", status="pending", rawInput={
        "providerIdentifier": "determinflow", "toolName": "check_main_progress", "args": {"detail": True},
    })
    update("tool_call_update", toolCallId="df-tool", status="in_progress")
    update("tool_call_update", toolCallId="df-tool", status="completed", content=[
        {"type": "content", "content": content("progress")},
    ], rawOutput={"success": True})

    update("tool_call", toolCallId="task-1", title="Task: check files", status="pending", rawInput={
        "_toolName": "task", "prompt": "Inspect changed files",
    })
    update("tool_call_update", toolCallId="task-1", status="in_progress")
    meta = {"cursor": {"toolCallId": "task-1"}}
    update("subagent_spawned", subagentSessionId="child-1", name="explore", task="Inspect changed files", _meta=meta)
    update("agent_message_chunk", session_id="child-1", content=content("child only"))
    update("tool_call_update", toolCallId="task-1", status="completed", rawOutput={"isBackground": True})
    update("subagent_state_update", subagentSessionId="child-1", state="completed", _meta=meta)
    update("agent_message_chunk", content=content("done"))
    update("usage_update", used=25, usage={"inputTokens": 10, "outputTokens": 3, "cachedReadTokens": 2})
    send(id=request_id, result={"stopReason": "end_turn"})


def main():
    global AUTH_REQUIRED, PROMPT_ID
    args = sys.argv[1:]
    log({
        "argv": args, "cwd": os.getcwd(),
        "env": {key: os.environ.get(key) for key in ("HOME", "CURSOR_CONFIG_DIR", "DF_TEST_INHERITED")},
    })
    if args == ["--version"]:
        sys.stdout.write(os.environ.get("DF_TEST_CURSOR_VERSION", "2026.10.16-e3cb207") + "\n")
        return
    if args == ["status", "--format", "json"]:
        sys.stdout.write(json.dumps({"status": LOGIN_STATUS, "message": "unpublished-vendor-status"}))
        return
    if args == ["models"]:
        models_file = os.environ.get("DF_TEST_CURSOR_MODELS")
        if models_file is None:
            sys.exit(2)
        sys.stdout.write(Path(models_file).read_text())
        return
    if not args or args[-1] != "acp":
        sys.exit(2)
    if "--model" in args:
        CONFIG["model"] = args[args.index("--model") + 1].split("[", 1)[0]
    for line in sys.stdin:
        message = json.loads(line)
        log(message)
        method, request_id = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method == "initialize":
            client_info = params.get("clientInfo")
            if not isinstance(client_info, dict) or not isinstance(client_info.get("version"), str):
                send(id=request_id, error={"code": -32602, "message": "Invalid params"})
                continue
            send(id=request_id, result={
                "protocolVersion": 1, "agentCapabilities": {"loadSession": True},
                "authMethods": [{"id": "cursor_login"}],
            })
        elif method == "authenticate":
            AUTH_REQUIRED = False
            send(id=request_id, result={})
        elif method in ("session/new", "session/load"):
            if AUTH_REQUIRED:
                send(id=request_id, error={"code": -32000, "message": "unpublished-vendor-error"})
                continue
            result = {}
            if method == "session/new":
                result["sessionId"] = SESSION_ID
            else:
                CONFIG.update(mode="plan", model="last-used", effort="low", context="200k")
                update("agent_message_chunk", content=content("replayed"))
            send(id=request_id, result={**result, "configOptions": config_options()})
        elif method == "session/set_config_option":
            CONFIG[params["configId"]] = params["value"]
            send(id=request_id, result={"configOptions": config_options()})
        elif method == "session/prompt":
            user_text = params["prompt"][-1]["text"]
            if user_text == "crash":
                os._exit(18)
            if user_text == "hold":
                PROMPT_ID = request_id
                update("agent_thought_chunk", content=content("holding"))
            elif user_text == "normal":
                normal_turn(request_id)
            else:
                update("agent_message_chunk", content=content(user_text))
                send(id=request_id, result={"stopReason": "end_turn"})
        elif method == "session/cancel":
            send(id=PROMPT_ID, result={"stopReason": "cancelled"})
    log({"closed": True})


if __name__ == "__main__":
    main()
