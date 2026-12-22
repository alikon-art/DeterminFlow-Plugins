"""DF-managed Antigravity PreToolUse hook."""
from __future__ import annotations

import json
import sys


def main() -> None:
    event = json.load(sys.stdin)
    reply = {}
    if event.get("hookEventName") == "PreToolUse":
        reply = {
            "decision": "deny",
            "reason": (
                "这是 DeterminFlow 的固定限制。不要重试，也不要换用其他原生工具。"
                "需要委派请使用 DF 的 create_sub_session，需要提问请使用 DF 的问用户工具。"
            ),
        }
    sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
