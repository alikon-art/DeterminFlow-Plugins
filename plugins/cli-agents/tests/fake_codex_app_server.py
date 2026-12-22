"""可控的 Codex CLI 和 app-server 替身。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

THREAD_ID = "thread-123"
TURN_ID = "turn-456"
PRIVATE_ERROR = "vendor-private-error"
METHODS = ("thread/start", "thread/resume", "turn/start", "turn/interrupt", "skills/list")

SERVER_REQUESTS = {
    "item/commandExecution/requestApproval": {},
    "item/fileChange/requestApproval": {},
    "item/permissions/requestApproval": {"permissions": {"network": {"enabled": True}}},
    "item/tool/requestUserInput": {},
    "mcpServer/elicitation/request": {},
    "item/tool/call": {},
    "account/chatgptAuthTokens/refresh": {},
}


def write(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def notify(method: str, **params) -> None:
    write({"method": method, "params": params})


def item_notice(method: str, **item) -> None:
    notify(method, threadId=THREAD_ID, turnId=TURN_ID, item=item)


def finish(status: str = "completed", error: dict | None = None, items: list | None = None) -> None:
    notify("turn/completed", threadId=THREAD_ID, turn={
        "id": TURN_ID, "status": status, "error": error, "items": items or [],
    })


def rate_limits(percent: int, **extra) -> None:
    notify("account/rateLimits/updated", rateLimits={
        "primary": {"usedPercent": percent, "windowDurationMins": 300, "resetsAt": 1796094000},
        "secondary": {"usedPercent": 10, "windowDurationMins": 10080, "resetsAt": 1796598000},
        **extra,
    })


def successful_turn() -> None:
    rate_limits(25)
    notify("item/reasoning/textDelta", threadId=THREAD_ID, turnId=TURN_ID, itemId="reason", delta="详细思考")
    notify("item/reasoning/summaryTextDelta", threadId=THREAD_ID, turnId=TURN_ID, itemId="reason", delta="思考摘要")
    item_notice("item/completed", id="reason", type="reasoning", content=["详细思考"], summary=["思考摘要"])
    item_notice("item/completed", id="preamble", type="agentMessage", text="处理中", phase="commentary")

    tool = {
        "id": "tool", "type": "mcpToolCall", "server": "determinflow",
        "tool": "mcp__determinflow__list_sessions", "arguments": {"limit": 3},
    }
    item_notice("item/started", **tool, status="inProgress")
    item_notice("item/completed", **tool, status="completed", result={"content": [{"type": "text", "text": "3 sessions"}]})
    command = {"id": "command", "type": "commandExecution", "command": "false", "cwd": os.getcwd()}
    item_notice("item/started", **command, status="inProgress")
    item_notice("item/completed", **command, status="failed", exitCode=1, aggregatedOutput="failed")

    usage = {"inputTokens": 12, "outputTokens": 6, "cachedInputTokens": 4, "reasoningOutputTokens": 2, "totalTokens": 18}
    # total 属于线程，last 才是这一条模型用量。
    total = {key: value * 3 for key, value in usage.items()}
    for _ in range(2):
        notify("thread/tokenUsage/updated", threadId=THREAD_ID, turnId=TURN_ID, tokenUsage={"last": usage, "total": total})
    rate_limits(94)

    notify("item/agentMessage/delta", threadId="other-thread", turnId=TURN_ID, itemId="other", delta="foreign")
    notify("item/agentMessage/delta", threadId=THREAD_ID, turnId=TURN_ID, itemId="final", delta="已完成")
    final = {"id": "final", "type": "agentMessage", "text": "已完成", "phase": "final_answer"}
    item_notice("item/completed", **final)
    finish(items=[final])


def serve(scenario: str, record) -> None:
    pending_replies = set()
    for line in sys.stdin:
        message = json.loads(line)
        record(message)
        if "method" not in message:
            pending_replies.discard(message["id"])
            if not pending_replies:
                successful_turn()
            continue
        method = message["method"]
        request_id = message.get("id")
        result = {}
        if method == "initialize":
            result = {} if scenario == "invalid-handshake" else {
                "userAgent": "fake_codex/0.172.0", "codexHome": "/fake", "platformFamily": "unix", "platformOs": "fake",
            }
        elif method == "initialized":
            continue
        elif method == "model/list":
            if scenario == "models-hang":
                continue
            if scenario == "models-error":
                result = {"unexpected": PRIVATE_ERROR}
            elif message["params"] == {}:
                result = {"data": [{"id": "catalog-1", "model": "codex-first"}], "nextCursor": "page-2"}
            else:
                assert message["params"] == {"cursor": "page-2"}
                result = {"data": [{"id": "catalog-2", "model": "codex-second"}], "nextCursor": None}
        elif method == "skills/list":
            if scenario == "invalid-skills-list":
                result = {"data": [{"skills": [{"scope": "user", "enabled": True}]}]}
            else:
                result = {"data": [{"skills": [
                    {"scope": "user", "path": "/synthetic/user skill/SKILL.md", "enabled": True},
                    {"scope": "repo", "path": "/synthetic/repo skill/SKILL.md", "enabled": True},
                ]}]}
        elif method in ("thread/start", "thread/resume"):
            # 新线程没有名称，用户在终端里改过名的线程恢复时才带上。
            result = {"thread": {"id": message["params"].get("threadId", THREAD_ID),
                                 "name": "终端里改的名称" if method == "thread/resume" else None}}
        elif method == "turn/start":
            notify("turn/started", threadId=THREAD_ID, turn={"id": TURN_ID, "status": "inProgress", "items": []})
            if scenario == "exit-before-response":
                return
            write({"id": request_id, "result": {"turn": {"id": TURN_ID, "status": "inProgress", "items": []}}})
            if scenario == "interrupt":
                continue
            if scenario == "server-requests":
                pending_replies = set(SERVER_REQUESTS)
                for rpc, params in SERVER_REQUESTS.items():
                    write({"id": rpc, "method": rpc, "params": params})
                continue
            if scenario == "quota":
                rate_limits(100, rateLimitReachedType="rate_limit_reached")
                finish("failed", {"codexErrorInfo": "usageLimitExceeded", "message": PRIVATE_ERROR})
                continue
            if scenario in ("unauthorized", "rateLimitExceeded"):
                finish("failed", {"codexErrorInfo": scenario, "message": PRIVATE_ERROR})
                continue
            if scenario == "unavailable":
                error = {"codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 502}}, "message": PRIVATE_ERROR}
                notify("error", error=error, threadId=THREAD_ID, turnId=TURN_ID, willRetry=False)
                finish("failed", {"message": PRIVATE_ERROR})
                continue
            successful_turn()
            if scenario == "exit-idle":
                return
            continue
        elif method == "turn/interrupt":
            assert message["params"] == {"threadId": THREAD_ID, "turnId": TURN_ID}
            finish("interrupted")
        else:
            raise ValueError(f"unexpected client method {method}")
        write({"id": request_id, "result": result})


def main(argv: list[str]) -> int:
    scenario = Path(os.environ["FAKE_CODEX_SCENARIO"]).read_text()

    def record(message: dict) -> None:
        with Path(os.environ["FAKE_CODEX_TRANSCRIPT"]).open("a") as stream:
            stream.write(json.dumps(message, ensure_ascii=False) + "\n")

    record({"argv": argv, "cwd": os.getcwd(), "codex_home": os.environ.get("CODEX_HOME"), "pid": os.getpid()})
    if argv == ["--version"]:
        version = {"old": "codex-cli 0.171.9", "wrong-cli": "other-cli 1.2.3", "future": "codex-cli 0.300.0"}
        sys.stdout.write(version.get(scenario, "codex-cli 0.172.0") + "\n")
        return 0
    if argv == ["login", "status"]:
        if scenario == "not-logged-in":
            sys.stderr.write(f"{PRIVATE_ERROR}\nNot logged in\n")
            return 1
        if scenario == "login-error":
            sys.stderr.write(PRIVATE_ERROR)
            return 1
        sys.stderr.write("Logged in using ChatGPT\n")
        return 0
    if argv[:2] == ["app-server", "generate-json-schema"]:
        methods = [method for method in METHODS if scenario != "missing-method" or method != "turn/interrupt"]
        directory = Path(argv[argv.index("--out") + 1])
        (directory / "ClientRequest.json").write_text(json.dumps({
            "oneOf": [{"properties": {"method": {"enum": [method]}}} for method in methods],
        }))
        return 0
    assert argv[:5] == ["app-server", "--disable", "multi_agent", "--disable", "multi_agent_v2"], argv
    assert argv[5:7] == ["-c", "agents.enabled=false"], argv
    serve(scenario, record)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
