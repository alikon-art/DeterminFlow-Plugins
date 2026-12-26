"""Plugin 清单、依赖边界静态检查、隔离安装布局加载与扩展宿主登记测试。"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib

from determinflow_plugin_cli_agents.backend.antigravity_registration import ANTIGRAVITY_RUNTIME
from determinflow_plugin_cli_agents.backend.claude_probe import probe_claude
from determinflow_plugin_cli_agents.backend.claude_registration import CLAUDE_RUNTIME
from determinflow_plugin_cli_agents.backend.claude_runtime import ClaudeCliSessionRuntime
from determinflow_plugin_cli_agents.backend.codex_registration import CODEX_RUNTIME
from determinflow_plugin_cli_agents.backend.cursor_registration import CURSOR_RUNTIME
from determinflow_plugin_cli_agents.backend.extension import create_extension
from determinflow_plugin_cli_agents.backend.grok_registration import GROK_RUNTIME
from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    SUBAGENTS_DISABLE,
    TERMINAL_TAKEOVER,
    TOOLS_IMAGES,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    ExtensionManifest,
)
from src.extension_api.registrar import ExtensionContributions, ExtensionRegistrar
from src.extension_host.manifest import parse_extension_manifest
from src.extension_host.plugin_preflight import validate_plugin_checkout

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = PLUGIN_ROOT.parents[1]
_REPOS = PLUGIN_ROOT.parents[2]
_DEFAULT_CORE = _REPOS / "determinflow"
if not _DEFAULT_CORE.is_dir():
    _DEFAULT_CORE = _REPOS / "DeterminFlow"
CORE_ROOT = Path(os.getenv("AI_COMPANY_CORE_ROOT", str(_DEFAULT_CORE))).resolve()
PACKAGE_NAME = "determinflow_plugin_cli_agents"


def _copy_isolated_checkout(destination: Path) -> Path:
    shutil.copytree(
        PLUGIN_ROOT,
        destination,
        ignore=shutil.ignore_patterns("tests", "__pycache__", ".pytest_cache", "*.pyc", "*.pyo"),
    )
    return destination


def test_manifest_preflight_and_catalog_registration() -> None:
    raw = tomllib.loads((PLUGIN_ROOT / "extension.toml").read_text(encoding="utf-8"))
    extension = raw["extension"]

    assert extension["id"] == "cli-agents"
    assert extension["name"] == "CLI Agents"
    assert extension["version"] == "0.1.1"
    assert extension["api_version"] == "1"
    assert extension["backend"] == f"{PACKAGE_NAME}.backend.extension:create_extension"
    assert extension["dependencies"] == []
    assert extension["capabilities"] == ["session.runtimes"]
    assert raw["installation"]["requirements"] == "requirements.txt"
    for unused in ("resources", "settings", "page", "lifecycle", "processes", "header_status"):
        assert unused not in raw

    requirements = [
        line.strip()
        for line in (PLUGIN_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert requirements == ["claude-agent-sdk==0.2.179"]

    parsed = parse_extension_manifest(PLUGIN_ROOT / "extension.toml")
    assert parsed.extension_id == "cli-agents"
    assert parsed.api_version == "1"
    assert parsed.requirements == "requirements.txt"

    validated = validate_plugin_checkout("cli-agents", PLUGIN_ROOT)
    assert validated.extension_id == "cli-agents"

    catalog = tomllib.loads((REPOSITORY_ROOT / "plugin-repository.toml").read_text(encoding="utf-8"))
    assert {"id": "cli-agents", "subdirectory": "plugins/cli-agents"} in catalog["plugins"]


def test_package_imports_only_allowed_modules() -> None:
    package_dir = PLUGIN_ROOT / PACKAGE_NAME
    py_files = sorted(package_dir.rglob("*.py"))
    assert any(path.stem.startswith("grok_") for path in py_files)
    assert any(path.stem.startswith("cursor_") for path in py_files)

    forbidden: list[tuple[str, int, str]] = []
    for path in py_files:
        relative_parts = path.relative_to(PLUGIN_ROOT).with_suffix("").parts
        package_parts = relative_parts[:-1] if relative_parts[-1] != "__init__" else relative_parts[:-1]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    # 相对导入必须停留在 determinflow_plugin_cli_agents 包内。
                    if node.level > len(package_parts):
                        forbidden.append((str(path.relative_to(PLUGIN_ROOT)), node.lineno, f".*{node.level}"))
                        continue
                    anchor = package_parts[: len(package_parts) - node.level + 1]
                    if not anchor or anchor[0] != PACKAGE_NAME:
                        forbidden.append((str(path.relative_to(PLUGIN_ROOT)), node.lineno, ".".join(anchor)))
                    continue
                imports = [node.module] if node.module else []
            elif isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            else:
                continue
            for name in imports:
                root = name.split(".", 1)[0]
                if (
                    root in sys.stdlib_module_names
                    or (path.name.startswith("claude_") and root == "claude_agent_sdk")
                    or root == PACKAGE_NAME
                    or name == "src.extension_api"
                    or name.startswith("src.extension_api.")
                ):
                    continue
                forbidden.append((str(path.relative_to(PLUGIN_ROOT)), node.lineno, name))
    assert forbidden == []


def test_register_declares_all_runtimes_without_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_io(*_args, **_kwargs):
        raise AssertionError("register() 不应触发外部进程或 I/O")

    monkeypatch.setattr(subprocess, "run", fail_io)
    monkeypatch.setattr(subprocess, "Popen", fail_io)
    monkeypatch.setattr(Path, "write_text", fail_io)
    extension = create_extension()
    contributions = ExtensionContributions()
    manifest = ExtensionManifest(extension_id="cli-agents", name="CLI Agents", version="0.1.1")
    extension.register(ExtensionRegistrar(manifest, contributions))

    assert contributions.session_runtimes == [
        ("cli-agents", CLAUDE_RUNTIME), ("cli-agents", CODEX_RUNTIME), ("cli-agents", GROK_RUNTIME),
        ("cli-agents", CURSOR_RUNTIME), ("cli-agents", ANTIGRAVITY_RUNTIME),
    ]
    declaration = CLAUDE_RUNTIME
    assert declaration.kind == "cli_claude"
    assert declaration.cli == "claude"
    assert declaration.label == "Claude Code"
    assert declaration.usage_accounting == "subscription"
    assert declaration.capabilities == frozenset({
        PROMPT_APPEND,
        TOOLS_INJECT,
        TOOLS_IMAGES,
        SUBAGENTS_DISABLE,
        TURN_INTERRUPT,
        SESSION_RESUME,
        TERMINAL_TAKEOVER,
    })
    assert declaration.execution is not None
    assert declaration.execution.create is ClaudeCliSessionRuntime
    assert declaration.execution.probe is probe_claude
    assert callable(declaration.execution.takeover)

    assert (CODEX_RUNTIME.kind, CODEX_RUNTIME.cli, CODEX_RUNTIME.label) == ("cli_codex", "codex", "Codex")
    assert CODEX_RUNTIME.usage_accounting == "subscription"
    assert CODEX_RUNTIME.capabilities == frozenset({
        PROMPT_APPEND, TOOLS_INJECT, TOOLS_IMAGES, SUBAGENTS_DISABLE, TURN_INTERRUPT, SESSION_RESUME,
    })
    assert CODEX_RUNTIME.execution is not None and CODEX_RUNTIME.execution.takeover is None

    assert (CURSOR_RUNTIME.kind, CURSOR_RUNTIME.cli, CURSOR_RUNTIME.label) == ("cli_cursor", "cursor", "Cursor")
    assert CURSOR_RUNTIME.usage_accounting == "subscription"
    assert CURSOR_RUNTIME.capabilities == frozenset({
        PROMPT_APPEND, TOOLS_INJECT, TOOLS_IMAGES, TURN_INTERRUPT, SESSION_RESUME,
    })
    assert CURSOR_RUNTIME.execution is not None and CURSOR_RUNTIME.execution.takeover is None
    assert (ANTIGRAVITY_RUNTIME.kind, ANTIGRAVITY_RUNTIME.cli) == ("cli_antigravity", "antigravity")
    assert ANTIGRAVITY_RUNTIME.usage_accounting == "subscription"
    assert ANTIGRAVITY_RUNTIME.capabilities == GROK_RUNTIME.capabilities
    assert ANTIGRAVITY_RUNTIME.execution is not None and ANTIGRAVITY_RUNTIME.execution.takeover is None


def test_isolated_checkout_loads_with_extension_api_only(tmp_path: Path) -> None:
    checkout = _copy_isolated_checkout(tmp_path / "isolated-checkout")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(checkout), str(CORE_ROOT)])

    probe_script = f"""
import importlib.abc
import sys
from pathlib import Path


class OnlyExtensionApiFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "src" or fullname == "src.extension_api" or fullname.startswith("src.extension_api."):
            return None
        if fullname.startswith("src.") or fullname == "claude_agent_sdk":
            raise ImportError(f"forbidden core import: {{fullname}}")
        return None


sys.meta_path.insert(0, OnlyExtensionApiFinder())

from determinflow_plugin_cli_agents.backend import extension as ext_mod
from src.extension_api import ExtensionManifest
from src.extension_api.registrar import ExtensionContributions, ExtensionRegistrar

assert Path(ext_mod.__file__).resolve().is_relative_to(Path({str(checkout)!r}).resolve())
ext = ext_mod.create_extension()
contributions = ExtensionContributions()
ext.register(ExtensionRegistrar(
    ExtensionManifest(extension_id="cli-agents", name="CLI Agents", version="0.1.1"),
    contributions,
))
assert [(owner, decl.kind, decl.cli) for owner, decl in contributions.session_runtimes] == [
    ("cli-agents", "cli_claude", "claude"), ("cli-agents", "cli_codex", "codex"),
    ("cli-agents", "cli_grok", "grok"), ("cli-agents", "cli_cursor", "cursor"),
    ("cli-agents", "cli_antigravity", "antigravity"),
]
"""
    completed = subprocess.run(
        [sys.executable, "-c", probe_script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_extension_host_registers_cli_agents_from_isolated_install_layout(tmp_path: Path) -> None:
    df_root = tmp_path / "df-root"
    (df_root / "config").mkdir(parents=True)
    (df_root / "config" / "extensions.json").write_text(
        json.dumps({"enabled": ["cli-agents"]}),
        encoding="utf-8",
    )
    installed = _copy_isolated_checkout(df_root / "extensions" / "cli-agents")

    env = dict(os.environ)
    # 只给 Core 根目录，不把仓库里的 plugins/cli-agents 放到 PYTHONPATH，验证宿主从隔离安装目录加载。
    env["PYTHONPATH"] = str(CORE_ROOT)

    host_script = f"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

from src.extension_api import (
    PROMPT_APPEND,
    SESSION_RESUME,
    SUBAGENTS_DISABLE,
    TERMINAL_TAKEOVER,
    TOOLS_IMAGES,
    TOOLS_INJECT,
    TURN_INTERRUPT,
    CoreRuntime,
)
from src.extension_host import ExtensionManager

df_root = Path({str(df_root)!r})
installed = Path({str(installed)!r}).resolve()


async def scenario():
    manager = ExtensionManager(df_root, discover_entry_points=False)
    state = manager.get_state("cli-agents")
    assert state["status"] == "loaded", f"unexpected state: {{state}}"

    entry = manager.session_runtime_registry.get("cli_claude")
    assert entry is not None
    assert entry.plugin_id == "cli-agents"
    assert entry.declaration.kind == "cli_claude"
    assert entry.declaration.cli == "claude"
    assert entry.declaration.label == "Claude Code"
    assert entry.declaration.usage_accounting == "subscription"
    assert entry.declaration.capabilities == frozenset({{
        PROMPT_APPEND,
        TOOLS_INJECT,
        TOOLS_IMAGES,
        SUBAGENTS_DISABLE,
        TURN_INTERRUPT,
        SESSION_RESUME,
        TERMINAL_TAKEOVER,
    }})
    codex = manager.session_runtime_registry.get("cli_codex")
    assert codex and codex.plugin_id == "cli-agents"
    assert codex.declaration.cli == "codex" and codex.declaration.capabilities == (
        entry.declaration.capabilities - {{TERMINAL_TAKEOVER}}
    )
    grok = manager.session_runtime_registry.get("cli_grok")
    assert grok and grok.plugin_id == "cli-agents"
    assert (grok.declaration.cli, grok.declaration.label, grok.declaration.usage_accounting) == (
        "grok", "Grok Build", "subscription",
    )
    assert grok.declaration.capabilities == codex.declaration.capabilities
    cursor = manager.session_runtime_registry.get("cli_cursor")
    assert cursor and cursor.plugin_id == "cli-agents"
    assert (cursor.declaration.cli, cursor.declaration.label, cursor.declaration.usage_accounting) == (
        "cursor", "Cursor", "subscription",
    )
    assert cursor.declaration.capabilities == frozenset({{
        PROMPT_APPEND, TOOLS_INJECT, TOOLS_IMAGES, TURN_INTERRUPT, SESSION_RESUME,
    }})
    antigravity = manager.session_runtime_registry.get("cli_antigravity")
    assert antigravity and antigravity.plugin_id == "cli-agents"
    assert (antigravity.declaration.cli, antigravity.declaration.label, antigravity.declaration.usage_accounting) == (
        "antigravity", "Antigravity", "subscription",
    )
    assert antigravity.declaration.capabilities == grok.declaration.capabilities
    for kind in ("cli_claude", "cli_codex", "cli_grok", "cli_cursor", "cli_antigravity"):
        assert manager.session_runtime_registry.unavailable_reason(kind) is not None

    loaded_mod = sys.modules["determinflow_plugin_cli_agents.backend.extension"]
    assert Path(loaded_mod.__file__).resolve().is_relative_to(installed)

    runtime = CoreRuntime(
        app=SimpleNamespace(include_router=lambda *_a, **_k: None, add_middleware=lambda *_a, **_k: None),
        session_manager=SimpleNamespace(),
        workflow_runtime=object(),
        tool_registry=SimpleNamespace(),
        event_publisher=None,
    )
    await manager.start(runtime)
    try:
        assert manager.get_state("cli-agents")["status"] == "running"
        for kind in ("cli_claude", "cli_codex", "cli_grok", "cli_cursor", "cli_antigravity"):
            assert manager.session_runtime_registry.unavailable_reason(kind) is None
    finally:
        await manager.stop()


asyncio.run(scenario())
"""
    completed = subprocess.run(
        [sys.executable, "-c", host_script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
