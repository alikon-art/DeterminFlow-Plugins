"""Antigravity ACP startup and credential-presence probe."""
from __future__ import annotations

import asyncio
import re
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Awaitable, Callable

from src.extension_api import CliRuntimeError

from .acp_rpc import AcpDisconnected, AcpRpc, AcpRpcError
from .antigravity_launch import account_has_token, ensure_account_hook, launch_arguments, launch_environment
from .cli_home import CliProviderIdError, cli_home_env, terminal_command, terminal_name
from .inspection import inspection_result, start_inspection_process
from .process_tree import cleanup_options, start_process

_AUTH_LINK = b"Open the following link to authenticate the ACP server: "
_VERSION = re.compile(r"^(?:v|agy_acp_server_)?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")
_VENDOR_NAMES = {"Antigravity ACP Server", "antigravity-acp"}
_SESSION_CLOSE_TIMEOUT = 1


class AntigravitySignInRequired(RuntimeError):
    pass


def needs_sign_in(error: dict[str, Any]) -> bool:
    code = error.get("code")
    return code == -32000 or (
        code == -32603 and str(error.get("message", "")).startswith("No browser is available here")
    )


def _auth_line(line: bytes) -> Exception | None:
    return AntigravitySignInRequired() if line.startswith(_AUTH_LINK) else None


def _login_command(cli_path: str, account: Path) -> str:
    script = Path(__file__).with_name("antigravity_login.py").resolve()
    return terminal_command([sys.executable, str(script), "--cli-path", cli_path, "--account-dir", str(account)])


def login_reason(cli_path: str, account: Path) -> str:
    return f"Antigravity 尚未登录。请在{terminal_name()}运行 `{_login_command(cli_path, account)}`"


def prepare_account(provider_id: str | None) -> Path:
    try:
        account = Path(cli_home_env("antigravity", provider_id, create=True)["GEMINI_HOME"])
        ensure_account_hook(account)
        return account
    except ValueError as exc:
        raise unavailable(str(exc)) from None
    except OSError:
        raise unavailable("无法准备 Antigravity 专用目录或账号钩子") from None


def unavailable(message: str) -> CliRuntimeError:
    return CliRuntimeError(message, code="runtime_unavailable")


async def start_acp(
    cli_path: str, account: Path, cwd: str,
    on_disconnect: Callable[[], None],
    on_notification: Callable[[str, dict[str, Any]], Awaitable[None]],
    on_request: Callable[[str, dict[str, Any]], dict[str, Any]],
    *,
    inspection: bool = False,
) -> AcpRpc:
    start = start_inspection_process if inspection else start_process
    session_options = {} if inspection else {"new_session": True}
    process = await start(
        *launch_arguments(cli_path, account), cwd=cwd, env=launch_environment(account),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=4 * 1024 * 1024, **session_options,
    )
    return AcpRpc(
        process, on_disconnect, on_notification, on_request,
        line_error=_auth_line, process_group=True, inspection=inspection,
    )


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


async def initialize(rpc: AcpRpc) -> str:
    info = await rpc.request("initialize", {
        "protocolVersion": 1,
        "clientInfo": {"name": "DeterminFlow", "title": "DeterminFlow", "version": "0.1.0"},
        "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
    })
    agent = _object(info.get("agentInfo"))
    name = agent.get("name")
    if not isinstance(name, str) or name not in _VENDOR_NAMES:
        raise unavailable("cli_path 未指向可识别的 Antigravity ACP Server")
    if type(info.get("protocolVersion")) is not int or info["protocolVersion"] != 1:
        raise unavailable("Antigravity 未声明 ACP 协议版本 1")
    methods = info.get("authMethods")
    if not isinstance(methods, list) or not any(_object(item).get("id") == "oauth-personal" for item in methods):
        raise unavailable("Antigravity 未声明个人 Google 登录 oauth-personal")
    version = agent.get("version")
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise unavailable("Antigravity ACP 版本缺失或格式无效")
    if tuple(int(part) for part in match.groups()) < (1, 5, 1):
        raise unavailable("Antigravity ACP 低于最低支持版本 1.5.1")

    capabilities = _object(info.get("agentCapabilities"))
    extension = _object(_object(capabilities.get("_meta")).get("antigravity"))
    if _object(extension.get("systemPrompt")).get("append") is not True:
        raise unavailable("Antigravity 未声明系统提示追加能力")
    if not isinstance(_object(capabilities.get("sessionCapabilities")).get("resume"), dict):
        raise unavailable("Antigravity 未声明 ACP 会话恢复能力")
    return version


async def authenticate(rpc: AcpRpc, account: Path) -> None:
    await rpc.request("authenticate", {"methodId": "oauth-personal"})
    try:
        has_token = account_has_token(account)
    except OSError:
        has_token = False
    if not has_token:
        raise unavailable("Antigravity 账号隔离可能失效：已登录，但专用目录内没有普通令牌文件")


async def _ignore_notification(_method: str, _params: dict[str, Any]) -> None:
    pass


def _unsupported(_method: str, _params: dict[str, Any]) -> dict[str, Any]:
    return {"error": {"code": -32601, "message": "Unsupported client method"}}


def _model_ids(entries: Any, key: str) -> list[str]:
    if not isinstance(entries, list):
        raise ValueError("invalid Antigravity model entries")
    models = [_object(entry).get(key) for entry in entries]
    if any(not isinstance(model, str) or not model.strip() for model in models):
        raise ValueError("invalid Antigravity model ID")
    return models


def _parse_models(session: dict[str, Any]) -> list[str]:
    options = session.get("configOptions")
    if options is not None and not isinstance(options, list):
        raise ValueError("invalid Antigravity configOptions")
    for option in options or []:
        config = _object(option)
        if config.get("id") != "model" and config.get("category") != "model":
            continue
        if config.get("type", "select") != "select":
            return []
        entries = config.get("options")
        if not isinstance(entries, list):
            raise ValueError("invalid Antigravity model options")
        models: list[str] = []
        for entry in entries:
            choice = _object(entry)
            choices = [choice] if "value" in choice else choice.get("options")
            models.extend(_model_ids(choices, "value"))
        return models
    legacy_models = session.get("models")
    return [] if legacy_models is None else _model_ids(_object(legacy_models).get("availableModels"), "modelId")


async def _discover_models(rpc: AcpRpc, cwd: str, version: str) -> dict[str, Any]:
    try:
        session = await rpc.request("session/new", {"cwd": cwd, "mcpServers": []})
        session_id = session.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("missing Antigravity session ID")
        try:
            models = _parse_models(session)
        finally:
            with suppress(AcpRpcError, AcpDisconnected, AntigravitySignInRequired, OSError, TimeoutError):
                await rpc.request("session/close", {"sessionId": session_id}, timeout=_SESSION_CLOSE_TIMEOUT)
    except CliRuntimeError as error:
        return inspection_result("ready", version, models_error=str(error))
    except TimeoutError:
        return inspection_result("ready", version, models_error="拉取 Antigravity 模型超时")
    except (AcpRpcError, AcpDisconnected, AntigravitySignInRequired, OSError, ValueError):
        return inspection_result("ready", version, models_error="无法读取 Antigravity ACP 模型列表")
    return inspection_result("ready", version, models=models)


async def _inspect_antigravity(
    provider: dict[str, str], include_models: bool, *, legacy: bool = False,
) -> dict[str, Any]:
    cli_path = provider["cli_path"]
    version = None
    reason = None
    login_account = None
    try:
        account = await asyncio.to_thread(prepare_account, provider.get("provider_id"))
        with tempfile.TemporaryDirectory(prefix="df-antigravity-", **cleanup_options()) as cwd:
            rpc = await start_acp(
                cli_path, account, cwd, lambda: None, _ignore_notification, _unsupported, inspection=not legacy,
            )
            try:
                version = await initialize(rpc)
                await authenticate(rpc, account)
                if include_models:
                    return await _discover_models(rpc, str(Path(cwd).resolve()), version)
            finally:
                await rpc.close()
    except CliProviderIdError as error:
        if legacy:
            raise
        reason = str(error)
    except CliRuntimeError as error:
        reason = str(error)
    except AntigravitySignInRequired:
        login_account = account
    except AcpRpcError as error:
        if needs_sign_in(_object(error.error)):
            login_account = account
        else:
            reason = "Antigravity 无法完成 ACP 探测"
    except (AcpDisconnected, OSError, TimeoutError):
        reason = "无法连接或初始化 Antigravity ACP"
    if login_account is not None:
        return inspection_result(
            "unauthenticated", version, reason=login_reason(cli_path, login_account),
            login_command=_login_command(cli_path, login_account),
        )
    if reason is not None:
        return inspection_result("error", version, reason=reason)
    return inspection_result("ready", version)


async def inspect_antigravity(provider: dict[str, str], include_models: bool) -> dict[str, Any]:
    return await _inspect_antigravity(provider, include_models)


async def probe_antigravity(provider: dict[str, str], model_name: str) -> dict[str, Any]:
    result = await _inspect_antigravity(provider, False, legacy=True)
    reason = result["reason"]
    return {
        "ok": reason is None, "provider_type": "cli_agent", "cli": "antigravity", "cli_path": provider["cli_path"],
        "version": result["version"], "logged_in": reason is None, "model": model_name,
        "usage_accounting": "subscription", **({"reason": reason} if reason else {}),
    }
