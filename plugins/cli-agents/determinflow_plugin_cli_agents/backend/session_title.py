"""把 CLI 自己维护的会话名称交给宿主。"""
from __future__ import annotations

from typing import Any


async def report_title(host: Any, title: Any) -> None:
    """旧版 Core 没有这个接口时跳过，会话名称沿用首条消息。"""
    report = getattr(host, "report_title", None)
    if report is not None and isinstance(title, str) and title.strip():
        await report(title)


async def accept_title_update(host: Any, update: dict[str, Any]) -> bool:
    """处理会话名称更新，返回是否为这类更新。名称常在一轮结束后才到。

    ACP 标准更新是 session_info_update，session_summary_generated 是 Grok Build 自己的写法。
    """
    kind = update.get("sessionUpdate")
    if kind == "session_info_update":
        await report_title(host, update.get("title"))
    elif kind == "session_summary_generated":
        await report_title(host, update.get("session_summary"))
    else:
        return False
    return True
