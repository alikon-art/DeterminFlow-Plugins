from __future__ import annotations

import os
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_REPOS = PLUGIN_ROOT.parents[2]
_DEFAULT_CORE = _REPOS / "determinflow"
if not _DEFAULT_CORE.is_dir():
    _DEFAULT_CORE = _REPOS / "DeterminFlow"
CORE_ROOT = Path(
    os.getenv("AI_COMPANY_CORE_ROOT", str(_DEFAULT_CORE))
).resolve()

sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
if CORE_ROOT.is_dir():
    sys.path.insert(0, str(CORE_ROOT))
