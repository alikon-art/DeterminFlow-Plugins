"""Select the configured Cursor model and its advertised thought level."""
from __future__ import annotations

from typing import Any

from src.extension_api import CliRuntimeError

from .acp_rpc import AcpRpc

_LEVELS = {"none": 0, "off": 0, "minimal": 1, "low": 2, "medium": 3,
           "high": 4, "xhigh": 5, "max": 5, "ultra": 6}


def _effort_option(
    options: list[dict[str, Any]], requested: str, overrides: dict[str, str],
) -> tuple[str, str] | None:
    level = _LEVELS["ultra"] if requested == "max" else _LEVELS.get(requested)
    if level is None:
        return None
    thought_options = [item for item in options if item.get("category") == "thought_level"]
    if any(item["id"] in overrides for item in thought_options):
        return None
    for item in thought_options:
        values = [choice["value"] for choice in item.get("options", [])]
        ranked = sorted((_LEVELS[value], value) for value in values if value in _LEVELS)
        if ranked:
            supported = [value for rank, value in ranked if rank <= level]
            return item["id"], supported[-1] if supported else ranked[0][1]
    for item in thought_options:
        values = {choice["value"] for choice in item.get("options", [])}
        if values == {"true", "false"}:
            return item["id"], "false" if level <= _LEVELS["minimal"] else "true"
    return None


async def configure_cursor_model(
    rpc: AcpRpc, session_id: str, response: dict[str, Any], model: str, effort: str,
) -> None:
    options = response.get("configOptions") or []

    async def select(key: str, value: str, label: str) -> None:
        nonlocal options
        item = next((item for item in options if item.get("id") == key), None)
        current = item.get("currentValue") if item else None
        if key == "model" and current is None:
            current = (response.get("models") or {}).get("currentModelId")
        if current == value:
            return
        selected = await rpc.request("session/set_config_option", {
            "sessionId": session_id, "configId": key, "value": value,
        })
        options = selected.get("configOptions") or []
        if not any(item.get("id") == key and item.get("currentValue") == value for item in options):
            raise CliRuntimeError(f"Cursor Agent 未选中配置的{label}", code="runtime_unavailable")

    # session/load restores the last used model, even when --model was supplied.
    name, bracket, parameters = model.partition("[")
    overrides = {}
    if bracket and parameters.endswith("]"):
        for part in parameters[:-1].split(","):
            key, separator, value = part.partition("=")
            if separator:
                overrides[key.strip()] = value.strip()
    if any(item.get("id") == "mode" for item in options):
        await select("mode", "agent", "执行模式")
    if name:
        await select("model", name, "模型")
    for key, value in overrides.items():
        await select(key, value, "模型参数")
    selected_effort = _effort_option(options, effort, overrides)
    if selected_effort is not None:
        await select(*selected_effort, "思考档位")
