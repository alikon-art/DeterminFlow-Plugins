"""Windows branches of the process helper, checked with stand-ins on POSIX."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from importlib import import_module, util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from determinflow_plugin_cli_agents.backend import (
    acp_rpc, antigravity_launch, claude_launch, claude_probe, claude_runtime, cli_home, codex_rpc, grok_config,
    process_tree,
)
from src.extension_api import CliRuntimeError

BACKEND = Path(process_tree.__file__).parent
POSIX_MODULES = {"fcntl", "grp", "posix", "pty", "pwd", "resource", "syslog", "termios", "tty"}
POSIX_NAMES = {
    "os": {
        "O_NOFOLLOW", "O_NONBLOCK", "chown", "fchmod", "fchown", "fork", "forkpty", "getegid", "geteuid", "getgid",
        "getpgid", "getpgrp", "getsid", "getuid", "killpg", "lchown", "mkfifo", "openpty", "posix_spawn",
        "setpgid", "setpgrp", "setsid", "uname", "WNOHANG",
    },
    "signal": {"SIGALRM", "SIGCHLD", "SIGHUP", "SIGKILL", "SIGPIPE", "SIGQUIT", "SIGSTOP", "SIGUSR1", "SIGUSR2"},
}


def import_time_nodes(node):
    """Nodes evaluated when the module is imported; function bodies are not."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        children = [*node.args.defaults, *filter(None, node.args.kw_defaults), *getattr(node, "decorator_list", [])]
    else:
        yield node
        children = ast.iter_child_nodes(node)
    for child in children:
        yield from import_time_nodes(child)


def posix_only_imports(source):
    found = []
    for node in import_time_nodes(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names if alias.name.split(".")[0] in POSIX_MODULES]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names = POSIX_NAMES.get(node.module, set())
            found += [node.module] if node.module.split(".")[0] in POSIX_MODULES else []
            found += [f"{node.module}.{alias.name}" for alias in node.names if alias.name in names]
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.attr in POSIX_NAMES.get(node.value.id, set()):
                found.append(f"{node.value.id}.{node.attr}")
    return found


@pytest.mark.parametrize("source,expected", [
    ("from os import killpg", ["os.killpg"]),
    ("try:\n    import fcntl\nexcept ImportError:\n    fcntl = None", ["fcntl"]),
    ("import signal\ndef stop(sig=signal.SIGKILL): pass", ["signal.SIGKILL"]),
    ("import os, signal\ndef stop(pid):\n    import pwd\n    os.killpg(pid, signal.SIGKILL)", []),
])
def test_static_check_recognizes_import_time_use(source, expected):
    assert posix_only_imports(source) == expected


def test_no_module_needs_posix_only_names_at_import_time():
    files = sorted(BACKEND.parent.rglob("*.py"))
    assert len(files) > 25
    assert {path.name: names for path in files if (names := posix_only_imports(path.read_text(encoding="utf-8")))} == {}


def test_only_the_helper_starts_and_ends_processes():
    reserved = re.compile(
        r"killpg|getpgid|SIGKILL|SIGTERM|start_new_session|create_subprocess_(exec|shell)\(|"
        r"subprocess\.(run|Popen|call)\(|os\.exec|\.kill\(|\.terminate\("
    )
    users = {path.name for path in BACKEND.glob("*.py") if reserved.search(path.read_text(encoding="utf-8"))}
    assert users == {"process_tree.py"}


def test_every_adapter_imports_without_posix_only_names():
    script = f"""
import asyncio, os, shutil, signal, subprocess, sys, tempfile
import src.extension_api
for module, names in {POSIX_NAMES!r}.items():
    for name in names:
        vars(sys.modules[module]).pop(name, None)
for name in {POSIX_MODULES!r}:
    sys.modules[name] = None
sys.platform = "win32"
from determinflow_plugin_cli_agents.backend.extension import create_extension
from determinflow_plugin_cli_agents.backend import antigravity_login, process_tree
from determinflow_plugin_cli_agents.backend.codex_registration import CODEX_RUNTIME
assert process_tree.WINDOWS
create_extension()
print(*CODEX_RUNTIME.executables)
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    completed = subprocess.run([sys.executable, "-B", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split() == ["codex.exe", "codex.cmd", "codex.bat"]


CREATION_FLAGS = 0x08000000 | 0x200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(process_tree, "WINDOWS", True)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(signal, "CTRL_BREAK_EVENT", 1, raising=False)
    monkeypatch.setenv("SystemRoot", r"C:\Windows")


@pytest.fixture
def taskkill(windows, monkeypatch):
    run = Mock()
    monkeypatch.setattr(process_tree.subprocess, "run", run)
    return run


def assert_tree_killed(taskkill, pid):
    taskkill.assert_called_once()
    assert taskkill.call_args.args[0] == [r"C:\Windows\System32\taskkill.exe", "/T", "/F", "/PID", str(pid)]
    assert taskkill.call_args.kwargs["timeout"] and taskkill.call_args.kwargs["check"]


def batch_arguments(line):
    """Undo both cmd passes, then split the way a C runtime does."""
    program, _, rest = line.partition(" ")
    while program.endswith("^"):
        more, _, rest = rest.partition(" ")
        program += " " + more
    for _ in range(2):
        assert not re.search(r'[()%!"<>&|;,*?]', re.sub(r"\^.", "", rest))
        rest = re.sub(r"\^(.)", r"\1", rest)
    arguments, current, quoted, position = [], "", False, 0
    while position < len(rest):
        slashes = len(re.match(r"\\*", rest[position:])[0])
        position += slashes
        if rest[position:position + 1] == '"':
            current += "\\" * (slashes // 2)
            if slashes % 2:
                current += '"'
            else:
                quoted = not quoted
            position += 1
            continue
        current += "\\" * slashes
        if position < len(rest):
            if rest[position] == " " and not quoted:
                arguments.append(current)
                current = ""
            else:
                current += rest[position]
            position += 1
    return [re.sub(r"\^(.)", r"\1", program), *arguments, current]


BATCH_ARGV = [
    r"C:\Users\A & B\npm (x86)\codex.cmd", "app-server", "-c",
    'plugins={_default={enabled=false},"computer-use@openai-bundled"={enabled=true}}',
    r'server.command="C:\\Program Files\\df\\df.exe"', "C:\\trailing dir\\", "%PATH%", "a&calc.exe|b>c^d!", "", "中文",
]


def test_batch_command_line_survives_both_cmd_passes(windows):
    command, shell = process_tree._popen_command(BATCH_ARGV)
    assert shell
    assert batch_arguments(command) == BATCH_ARGV


@pytest.mark.parametrize("argument", ["two\nlines", "x" * 9000])
def test_batch_command_line_rejects_what_cmd_would_truncate(windows, argument):
    with pytest.raises(OSError):
        process_tree._popen_command([r"C:\npm\codex.cmd", argument])


@pytest.mark.parametrize("program", [r"C:\cli\codex.exe", r"C:\npm\codex.cmd", r"C:\npm\CODEX.BAT"])
@pytest.mark.parametrize("new_session", [True, False])
def test_start_uses_a_new_group_and_cmd_only_for_batch_files(windows, monkeypatch, program, new_session):
    spawn_exec, spawn_shell = AsyncMock(), AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_exec)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn_shell)
    asyncio.run(process_tree.start_process(program, "a b", new_session=new_session, cwd="C:\\ws"))
    if program.endswith(".exe"):
        spawn_exec.assert_awaited_once_with(program, "a b", cwd="C:\\ws", creationflags=CREATION_FLAGS)
        spawn_shell.assert_not_called()
    else:
        spawn_exec.assert_not_called()
        spawn_shell.assert_awaited_once()
        assert batch_arguments(spawn_shell.await_args.args[0]) == [program, "a b"]
        assert spawn_shell.await_args.kwargs == {"cwd": "C:\\ws", "creationflags": CREATION_FLAGS}


@pytest.mark.parametrize("siblings,expected", [
    (("codex.cmd",), "codex.cmd"), (("codex.cmd", "codex.exe"), "codex.exe"), ((), "codex"),
])
def test_extensionless_path_resolves_to_a_runnable_sibling(windows, tmp_path, siblings, expected):
    for name in ("codex", *siblings):
        (tmp_path / name).touch(mode=0o700)
    assert process_tree.resolve_executable(str(tmp_path / "codex")) == str(tmp_path / expected)


def test_force_kills_the_tree_and_falls_back_to_the_root(taskkill):
    process = Mock(pid=42, returncode=None)
    process_tree.end_process_tree(process, force=True, group=False)
    assert_tree_killed(taskkill, 42)
    process.kill.assert_not_called()

    for failure in (FileNotFoundError(), subprocess.TimeoutExpired("taskkill", 5),
                    subprocess.CalledProcessError(1, "taskkill")):
        process.kill.reset_mock()
        taskkill.side_effect = failure
        process_tree.end_process_tree(process, force=True, group=False)
        process.kill.assert_called_once_with()


def test_exited_root_is_never_signalled_by_pid(taskkill):
    process = Mock(pid=42, returncode=0)
    for force in (False, True):
        process_tree.end_process_tree(process, force=force, group=True)
    taskkill.assert_not_called()
    assert process.method_calls == []


@pytest.mark.parametrize("break_works", [True, False])
def test_acp_shutdown_waits_then_breaks_then_kills_the_tree(taskkill, break_works):
    order = []

    async def scenario():
        process = Mock(pid=321, returncode=None, stderr=None, stdout=asyncio.StreamReader())
        process.stdin.close.side_effect = lambda: order.append("stdin")
        process.wait = AsyncMock(side_effect=[TimeoutError, TimeoutError, 0])

        def send(event):
            order.append(event)
            if not break_works:
                raise OSError("no shared console")

        process.send_signal.side_effect = send
        taskkill.side_effect = lambda *_args, **_options: order.append("taskkill")

        async def ignore(*_):
            pass

        await acp_rpc.AcpRpc(process, lambda: None, ignore, lambda *_: {}).close()

    asyncio.run(scenario())
    assert order == ["stdin", signal.CTRL_BREAK_EVENT, "taskkill"]
    assert_tree_killed(taskkill, 321)


def test_codex_shutdown_kills_the_tree_after_its_wait(taskkill):
    async def scenario():
        process = Mock(pid=77, returncode=None, stdout=asyncio.StreamReader())
        process.wait = AsyncMock(side_effect=[TimeoutError, 0])
        await codex_rpc.CodexRpc(process, lambda: None).close()
        process.stdin.close.assert_called_once_with()

    asyncio.run(scenario())
    assert_tree_killed(taskkill, 77)


def test_synchronous_command_timeout_kills_the_tree(taskkill, monkeypatch):
    process = Mock(pid=9, returncode=None)
    process.communicate.side_effect = [subprocess.TimeoutExpired("codex", 3), ("", "")]
    popen = Mock(return_value=process)
    monkeypatch.setattr(process_tree.subprocess, "Popen", popen)
    with pytest.raises(subprocess.TimeoutExpired):
        process_tree.run_process([r"C:\npm\codex.cmd", "--version"], timeout=3, capture_output=True, text=True)
    assert_tree_killed(taskkill, 9)
    options = popen.call_args.kwargs
    assert options["shell"] is True and options["creationflags"] == CREATION_FLAGS and options["encoding"] == "utf-8"

    process.communicate.side_effect = [("out", "")]
    process.returncode = 3
    completed = process_tree.run_process([r"C:\cli\codex.exe", "--version"], timeout=3)
    assert (completed.returncode, completed.stdout) == (3, "out")
    assert popen.call_args.args == ([r"C:\cli\codex.exe", "--version"],)
    process.communicate.side_effect = [("", "")]
    with pytest.raises(subprocess.CalledProcessError):
        process_tree.run_process([r"C:\cli\codex.exe"], timeout=3, check=True)


def test_login_script_waits_for_the_command(windows, monkeypatch):
    call = Mock(return_value=7)
    monkeypatch.setattr(process_tree.subprocess, "call", call)
    with pytest.raises(SystemExit) as stopped:
        process_tree.replace_process([r"C:\cli\agy.exe", "acp"], {"A": "b"})
    assert stopped.value.code == 7
    call.assert_called_once_with([r"C:\cli\agy.exe", "acp"], shell=False, env={"A": "b"})


@pytest.mark.parametrize("vendor,program", [
    ("claude", "claude"), ("codex", "codex"), ("grok", "grok"), ("cursor", "cursor-agent"), ("antigravity", "agy"),
])
def test_registration_prefers_exe_on_windows(windows, vendor, program):
    name = f"determinflow_plugin_cli_agents.backend.{vendor}_registration"
    spec = util.spec_from_file_location(name, import_module(name).__file__)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = getattr(module, f"{vendor.upper()}_RUNTIME")
    assert runtime.executables == (f"{program}.exe", f"{program}.cmd", f"{program}.bat")


def test_core_finds_claude_exe_behind_an_earlier_npm_shim(windows, monkeypatch, tmp_path):
    from src.cli_agent.launch import resolve_cli_path

    npm, native = tmp_path / "npm", tmp_path / "native"
    for path in (npm / "claude.cmd", native / "claude.exe"):
        path.parent.mkdir()
        path.touch(mode=0o700)
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (npm, native))))
    monkeypatch.setenv("HOME", str(tmp_path))
    names = process_tree.executable_names("claude")
    assert resolve_cli_path({"cli": "claude"}, names) == str(native / "claude.exe")
    (native / "claude.exe").unlink()
    assert resolve_cli_path({"cli": "claude"}, names) == str(npm / "claude.cmd")


@pytest.mark.parametrize("path", [r"C:\npm\claude.cmd", r"C:\npm\claude.BAT", r"C:\npm\claude"])
def test_claude_shim_is_refused_before_the_sdk_or_any_process(taskkill, monkeypatch, tmp_path, path):
    monkeypatch.setenv("DF_CLAUDE_HOME", str(tmp_path / "homes"))
    monkeypatch.setattr(process_tree.subprocess, "Popen", Mock(side_effect=AssertionError("started")))
    provider = {"cli": "claude", "cli_path": path, "provider_id": "win"}
    inspected = asyncio.run(claude_probe.inspect_claude(provider, False))
    probed = asyncio.run(claude_probe.probe_claude(provider, "model"))
    assert inspected["status"] == "error" and probed["ok"] is False
    host = Mock()
    with pytest.raises(CliRuntimeError) as refused:
        claude_launch.build_agent_options(
            SimpleNamespace(provider=provider), host, {}, append_prompt_path="", stderr=print,
            resume_session_id=None, new_session_id=None,
        )
    host.write_private_file.assert_not_called()
    for reason in (inspected["reason"], probed["reason"], str(refused.value)):
        assert "claude.exe" in reason and "官方安装器" in reason and "供应商配置" in reason


def test_claude_executable_accepts_exe_and_requires_a_path(monkeypatch):
    for missing in (None, ""):
        with pytest.raises(CliRuntimeError):
            claude_launch.claude_executable(missing)
    assert claude_launch.claude_executable("/opt/claude") == "/opt/claude"
    monkeypatch.setattr(process_tree, "WINDOWS", True)
    assert claude_launch.claude_executable(r"C:\bin\Claude.EXE") == r"C:\bin\Claude.EXE"


@pytest.mark.parametrize("stuck", [True, False])
def test_claude_tree_is_ended_before_the_sdk_ends_only_the_root(taskkill, monkeypatch, stuck):
    monkeypatch.setattr(claude_runtime, "_WINDOWS_EXIT_TIMEOUT", 0.05)

    async def scenario():
        exited = asyncio.Event()
        process = Mock(pid=55, returncode=None)
        process.wait = exited.wait
        taskkill.side_effect = lambda *_args, **_options: exited.set()
        if not stuck:
            exited.set()
        client = SimpleNamespace(_transport=SimpleNamespace(_process=process), disconnect=exited.wait)
        runtime = SimpleNamespace(_title_task=None, _startup=SimpleNamespace(session_id="s"))
        runtime._end_stuck_tree = lambda value: claude_runtime.ClaudeCliSessionRuntime._end_stuck_tree(runtime, value)
        await asyncio.wait_for(claude_runtime.ClaudeCliSessionRuntime._disconnect_client(runtime, client), 5)

    asyncio.run(scenario())
    if stuck:
        assert_tree_killed(taskkill, 55)
    else:
        taskkill.assert_not_called()


def test_commands_shown_to_the_user_are_powershell(windows, monkeypatch, tmp_path):
    env = {"CODEX_HOME": r"C:\Users\O'Neil\df"}
    expected = r"$env:CODEX_HOME = 'C:\Users\O''Neil\df'; & 'C:\a b\codex.cmd' 'login'"
    command = cli_home.cli_login_command(r"C:\a b\codex.cmd", env, "login")
    assert command == expected
    assert cli_home.cli_argv(r"C:\a b\codex.cmd", env, "login")[-1] == expected
    assert "PowerShell" in cli_home.run_hint(command)
    monkeypatch.setenv("DF_CLAUDE_HOME", str(tmp_path))
    takeover = claude_launch.takeover_info(r"C:\bin\claude.exe", "C:\\ws", "ext", "win")
    assert takeover["command"].endswith(r"& 'C:\bin\claude.exe' '--resume=ext'")
    assert takeover["argv"] == ["powershell.exe", "-NoProfile", "-Command", takeover["command"]]


def test_antigravity_account_works_without_posix_ownership(windows, monkeypatch, tmp_path):
    for name in ("getuid", "O_NOFOLLOW", "O_NONBLOCK"):
        monkeypatch.delattr(os, name)
    monkeypatch.setattr(os, "O_BINARY", 0, raising=False)
    parent = tmp_path / "homes"
    parent.mkdir(mode=0o755)
    account = antigravity_launch.account_directory(parent / "win", create=True)
    for _ in range(2):
        antigravity_launch.ensure_account_hook(account)
    hooks = json.loads((account / "config/hooks.json").read_text(encoding="utf-8"))
    script = str(BACKEND / "antigravity_hook.py")
    command = hooks["determinflow"]["PreToolUse"][0]["hooks"][0]["command"]
    assert command == subprocess.list2cmdline([sys.executable, script])
    (parent / "link").symlink_to(account, target_is_directory=True)
    with pytest.raises(ValueError):
        antigravity_launch.account_directory(parent / "link", create=True)


def test_grok_ignores_skills_on_every_drive(windows):
    ignored = grok_config._managed_settings()["skills", "ignore"]
    assert {"/", "C:\\", "Z:\\"} <= set(ignored)


_TREE = """
import os, signal, subprocess, sys, time
depth, stubborn, trace = int(sys.argv[1]), sys.argv[2] == "True", sys.argv[3]
if stubborn:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if depth:
    subprocess.Popen([sys.executable, __file__, str(depth - 1), sys.argv[2], trace])
with open(trace, "a") as file:
    file.write(f"{os.getpid()}\\n")
time.sleep(60)
"""


def running(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.skipif(os.name == "nt", reason="exercises POSIX process groups")
@pytest.mark.parametrize("stubborn", [False, True])
def test_real_process_tree_is_gone_after_shutdown(tmp_path, monkeypatch, stubborn):
    script, trace = tmp_path / "fake_cli.py", tmp_path / "pids"
    script.write_text(_TREE)
    trace.touch()
    monkeypatch.setattr(acp_rpc, "_SHUTDOWN_TIMEOUT", 0.3)

    async def ignore(*_):
        pass

    async def scenario():
        process = await process_tree.start_process(
            sys.executable, str(script), "2", str(stubborn), str(trace), new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        rpc = acp_rpc.AcpRpc(process, lambda: None, ignore, lambda *_: {}, process_group=True)
        try:
            async with asyncio.timeout(10):
                while len(trace.read_text().splitlines()) < 3:
                    await asyncio.sleep(0.02)
            pids = [int(line) for line in trace.read_text().splitlines()]
            assert process.pid in pids and all(map(running, pids))
        finally:
            await rpc.close()
        assert process.returncode == -(signal.SIGKILL if stubborn else signal.SIGTERM)
        return pids

    pids = asyncio.run(scenario())
    deadline = time.monotonic() + 5
    while any(map(running, pids)) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not [pid for pid in pids if running(pid)]
