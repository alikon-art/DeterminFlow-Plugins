"""One session tree uses the browser at a time."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from .results import Failure

IDLE_SECONDS = 600
# Owner while the page belongs to a new conversation that has no session yet.
NEW_CONVERSATION = ""


class Sessions:
    """Read-only view of the session tree."""

    def __init__(self, manager: Any) -> None:
        self._manager = manager

    def _get(self, session_id: str) -> Any:
        return self._manager.sessions.get(session_id) or self._manager.get_session(session_id)

    def root(self, session_id: str) -> tuple[str, bool]:
        """(root session id, whether the session or one of its ancestors belongs to a workflow)."""
        workflow, seen = False, set()
        while session_id not in seen:
            seen.add(session_id)
            session = self._get(session_id)
            workflow = workflow or getattr(session, "runtime_scope", "") == "workflow"
            session_id = getattr(session, "parent_id", None) or session_id
        return session_id, workflow

    def title(self, session_id: str) -> str:
        if session_id == NEW_CONVERSATION:
            return "新对话"
        # Same fallback as Core's session list.
        return (str(getattr(self._get(session_id), "display_title", "") or "").strip() or "新会话")[:60]


class Lease:
    def __init__(self, sessions: Sessions, clock: Callable[[], float] = time.monotonic) -> None:
        self._sessions = sessions
        self._clock = clock
        self._owner: str | None = None
        self._used = 0.0
        self._released: set[str] = set()  # Given up by the user and not used again since.

    @property
    def owner(self) -> str | None:
        if self._owner is not None and self._clock() - self._used > IDLE_SECONDS:
            self._owner = None
        return self._owner

    def describe(self) -> dict[str, str] | None:
        owner = self.owner
        return None if owner is None else {"session_id": owner, "title": self._sessions.title(owner)}

    def released(self, root: str) -> bool:
        return root in self._released

    def use(self, root: str, *, take_over: bool = False) -> None:
        """Take or renew the browser for a session tree."""
        if not take_over and self.owner not in (None, root):
            raise Failure(
                "browser_in_use",
                f"浏览器正被会话《{self._sessions.title(self._owner)}》使用。"
                "它停止使用 10 分钟后会自动释放，用户也可以在本会话的浏览器页签里点「由本会话接手」。",
            )
        self._owner, self._used = root, self._clock()
        self._released.discard(root)

    def visible(self, root: str) -> None:
        """The page of this session is on screen, which counts as use.

        A session that got its id after the page was opened takes over from the new conversation. A page
        whose use the user has just released does not take the browser back by itself.
        """
        if self.owner == root or (self.owner in (None, NEW_CONVERSATION) and root not in self._released):
            self._owner, self._used = root, self._clock()

    def release(self) -> None:
        if self.owner is not None:
            self._released.add(self.owner)
        self._owner = None
