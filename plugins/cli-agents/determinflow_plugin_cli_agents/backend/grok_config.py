"""Keep the dedicated Grok configuration isolated without rewriting user settings."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import tomllib
from datetime import date, time
from pathlib import Path
from string import ascii_uppercase
from typing import Any

from src.extension_api import CliRuntimeError

from . import process_tree
from .grok_probe import grok_command

_CONFIG_LOCKS: dict[Path, threading.Lock] = {}
_CONFIG_LOCKS_GUARD = threading.Lock()
_HEADER = re.compile(r"^\s*\[(\[?)(.*?)\]\]?(?:\s*#.*)?\s*$")
_MANAGED = {
    ("skills", "paths"): [],
    # Grok matches filesystem prefixes even for symlinked skills.
    ("skills", "ignore"): ["/"],
    ("paths", "extra_rule_dirs"): [],
    ("plugins", "paths"): [],
    ("plugins", "enabled"): [],
    ("marketplace", "sources"): [],
    ("marketplace", "official_marketplace_auto_installed"): True,
    ("marketplace", "default_skills_installs_purged"): True,
    ("disable_web_search",): False,
}


def _managed_settings() -> dict[tuple[str, ...], Any]:
    if not process_tree.WINDOWS:
        return _MANAGED
    # Windows paths start with a drive, so "/" alone would match no skill.
    return {**_MANAGED, ("skills", "ignore"): ["/", *(f"{letter}:\\" for letter in ascii_uppercase)]}


def _field(node: dict, path: tuple[str, ...], default: Any = None) -> Any:
    for key in path[:-1]:
        node = node.get(key, {})
        if not isinstance(node, dict):
            raise ValueError("Grok 配置段格式不受支持")
    return node.get(path[-1], default)


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):
        return "{ " + ", ".join(_assign((key,), item).rstrip("\n") for key, item in value.items()) + " }"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value)
    return json.dumps(value, ensure_ascii=False)


def _assign(path: tuple[str, ...], value: Any) -> str:
    key = ".".join(json.dumps(part, ensure_ascii=False) for part in path)
    return f"{key} = {_toml_value(value)}\n"


def _patch_config(source: str, changes: dict[tuple[str, ...], Any]) -> str:
    expected = tomllib.loads(source)
    pending = {
        key: value for key, value in changes.items()
        if _field(expected, key) != value
    }
    if not pending:
        return source
    for key, value in pending.items():
        table = expected if len(key) == 1 else expected.setdefault(key[0], {})
        table[key[-1]] = value

    output: list[str] = []
    section: tuple[str, ...] = ()
    array_section = False
    drop_section = False
    statement = ""

    def flush_missing() -> None:
        for key in list(pending):
            if key[:-1] == section:
                output.append(_assign(key[-1:], pending.pop(key)))

    for line in source.splitlines(keepends=True):
        if not statement and (header := _HEADER.fullmatch(line)):
            if not drop_section and not array_section:
                flush_missing()
            array_section = bool(header[1])
            path_tree = tomllib.loads(f"[{header[2]}]")
            names: list[str] = []
            while path_tree:
                name, path_tree = next(iter(path_tree.items()))
                names.append(name)
            section = tuple(names)
            # When replacing [[marketplace.sources]], retain unrelated tables verbatim.
            drop_section = section[:2] == ("marketplace", "sources") and ("marketplace", "sources") in changes
            if not drop_section:
                output.append(line)
            continue
        if not statement and (not line.strip() or line.lstrip().startswith("#")):
            output.append(line)
            continue
        statement += line
        try:
            assignment = tomllib.loads(statement)
        except tomllib.TOMLDecodeError:
            continue
        if not drop_section:
            name, _, rhs = statement.partition("=")
            group = name.strip().strip("\"'")
            if not section and rhs.lstrip().startswith("{") and group in assignment:
                members = [key for key in pending if len(key) == 2 and key[0] == group]
                if members:
                    table = assignment[group]
                    for key in members:
                        table[key[-1]] = pending.pop(key)
                    output.append(_assign((group,), table))
                    statement = ""
                    continue
            match = next(
                (key for key in pending if not array_section and len(key) > len(section) and key[:len(section)] == section
                 and _field(assignment, key[len(section):], _MISSING) is not _MISSING),
                None,
            )
            if match is None:
                output.append(statement)
            else:
                output.append(_assign(match[len(section):], pending.pop(match)))
        statement = ""

    if statement:
        raise ValueError("无法逐项更新 Grok 配置")
    if not drop_section and not array_section:
        flush_missing()
    for key, value in pending.items():
        # A dotted key may already have defined its parent implicitly in the root.
        # Inserting the new sibling before the first table also works for header-defined tables.
        output.insert(0, _assign(key, value))
    result = "".join(part if part.endswith(("\n", "\r")) else part + "\n" for part in output)
    if tomllib.loads(result) != expected:
        raise ValueError("无法保留 Grok 配置中的其他字段")
    return result


_MISSING = object()


def _write_config(path: Path, changes: dict[tuple[str, ...], Any]) -> dict:
    if path.is_symlink():
        raise ValueError("Grok 专用配置文件必须是普通文件")
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        source = ""
    updated = _patch_config(source, changes)
    if updated != source:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(updated)
                file.close()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    return tomllib.loads(updated)


def _inventory(cli_path: str, env: dict[str, str], cwd: str) -> dict:
    result = grok_command(cli_path, env, "inspect", "--json", cwd=cwd)
    if result.returncode != 0:
        raise ValueError("无法读取 Grok 配置清单")
    inventory = json.loads(result.stdout)
    if not all(isinstance(inventory.get(key), list) for key in (
        "skills", "agents", "plugins", "hooks", "mcpServers", "projectInstructions", "marketplaces",
    )):
        raise ValueError("无法识别 Grok 配置清单")
    return inventory


def prepare_grok_config(cli_path: str, env: dict[str, str], cwd: str, bridge_name: str) -> None:
    try:
        path = Path(env["GROK_HOME"]) / "config.toml"
        with _CONFIG_LOCKS_GUARD:
            config_lock = _CONFIG_LOCKS.setdefault(path, threading.Lock())
        with config_lock:
            config = _write_config(path, _managed_settings())
            if any(config.get("agent", {}).get(key) for key in ("name", "definition")):
                raise CliRuntimeError("Grok 专用目录配置了自定义主 Agent", code="runtime_unavailable")
            inventory = _inventory(cli_path, env, cwd)
            plugins = {plugin["name"] for plugin in inventory["plugins"]}
            servers = {server["name"] for server in inventory["mcpServers"]}
            bridge_key = bridge_name.casefold().replace(" ", "_")
            if bridge_key in {name.casefold().replace(" ", "_") for name in servers}:
                raise CliRuntimeError("Grok 已有与 DF 工具桥重名的 MCP 配置", code="runtime_unavailable")
            if any(hook.get("source", {}).get("plugin_name") not in plugins for hook in inventory["hooks"]):
                raise CliRuntimeError("Grok 发现无法通过专用配置禁用的钩子", code="runtime_unavailable")
            if any(item.get("scope") != "project" or item.get("fileType") == "rules"
                   for item in inventory["projectInstructions"]):
                raise CliRuntimeError("Grok 发现无法禁用的全局指令或规则文件", code="runtime_unavailable")
            if inventory["marketplaces"]:
                raise CliRuntimeError("Grok 发现额外的市场来源", code="runtime_unavailable")
            if any(not skill.get("disabled") for skill in inventory["skills"]):
                raise CliRuntimeError("Grok 发现未隔离的 Skill", code="runtime_unavailable")

            # Accumulate names across workspaces using this account.
            _write_config(path, {
                ("plugins", "disabled"): sorted(plugins | set(config.get("plugins", {}).get("disabled", []))),
                ("disabled_mcp_servers",): sorted(servers | set(config.get("disabled_mcp_servers", []))),
            })
    except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        raise CliRuntimeError("无法维护或核对 Grok Build 专用配置", code="runtime_unavailable") from None
