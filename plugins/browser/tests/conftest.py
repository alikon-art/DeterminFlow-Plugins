from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_REPOS = PLUGIN_ROOT.parents[2]
_DEFAULT_CORE = _REPOS / "determinflow"
if not _DEFAULT_CORE.is_dir():
    _DEFAULT_CORE = _REPOS / "DeterminFlow"
CORE_ROOT = Path(os.getenv("AI_COMPANY_CORE_ROOT", str(_DEFAULT_CORE))).resolve()
sys.path[:0] = [str(CORE_ROOT), str(PLUGIN_ROOT)]


class Manager:
    """The part of Core's session manager the plugin reads."""

    def __init__(self, **sessions) -> None:
        self.sessions = {name: SimpleNamespace(**{"parent_id": None, "runtime_scope": "interactive",
                                                  "display_title": f"会话{name}", **values})
                         for name, values in sessions.items()}

    def get_session(self, session_id):
        return self.sessions.get(session_id)


@pytest.fixture
def manager() -> Manager:
    return Manager(a={}, a1={"parent_id": "a"}, b={}, flow={"runtime_scope": "workflow"}, flow1={"parent_id": "flow"})
