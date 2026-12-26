"""Tool result envelope (Core docs/tool-results.md) and the reasons this plugin reports."""

from __future__ import annotations

from typing import Any

# reason -> (code, retry). README lists the same reasons.
REASONS: dict[str, tuple[str, str]] = {
    "workflow_unsupported": ("failed_precondition", "stop"),
    "session_missing": ("failed_precondition", "stop"),
    "browser_in_use": ("failed_precondition", "ask_user"),
    "platform_unsupported": ("failed_precondition", "stop"),
    "component_missing": ("failed_precondition", "ask_user"),
    "browser_missing": ("failed_precondition", "ask_user"),
    "profile_in_use": ("failed_precondition", "ask_user"),
    "browser_start_failed": ("unavailable", "ask_user"),
    "core_outdated": ("failed_precondition", "ask_user"),
    "argument_invalid": ("invalid_argument", "fix_arguments"),
    "element_not_found": ("not_found", "refresh_first"),
    "option_not_found": ("not_found", "fix_arguments"),
    "tab_not_found": ("not_found", "fix_arguments"),
    "fill_mismatch": ("failed_precondition", "refresh_first"),
    "screenshot_required": ("failed_precondition", "refresh_first"),
    "screenshot_outdated": ("failed_precondition", "refresh_first"),
    "wait_timeout": ("deadline_exceeded", "retry_later"),
    "action_timeout": ("deadline_exceeded", "refresh_first"),
    "navigation_failed": ("unavailable", "retry_later"),
    "action_failed": ("failed_precondition", "refresh_first"),
}


class Failure(Exception):
    """An expected failure, shown to the model or the page as it is."""

    def __init__(self, reason: str, message: str, **state: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.state = state

    def envelope(self) -> dict[str, Any]:
        code, retry = REASONS[self.reason]
        error: dict[str, Any] = {"code": code, "reason": self.reason, "message": self.message[:200], "retry": retry}
        if self.state:
            error["state"] = self.state
        return {"ok": False, "error": error}


def success(data: dict[str, Any], notices: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": True, "status": "done", "data": data}
    if notices:
        result["notices"] = [notice[:200] for notice in notices[:5]]
    return result
