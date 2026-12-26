"""Starting, taking back and closing the browser, with the operating system replaced."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import signal
import subprocess
import sys
import time

import httpx
import pytest
from determinflow_plugin_browser.backend import browser as browser_module
from determinflow_plugin_browser.backend import component as component_module
from determinflow_plugin_browser.backend import osutil
from determinflow_plugin_browser.backend.browser import Browser
from determinflow_plugin_browser.backend.component import Component
from determinflow_plugin_browser.backend.results import Failure

PROGRAM = b"agent-browser program"


@pytest.fixture
def asset(monkeypatch):
    value = ("agent-browser-test", len(PROGRAM), hashlib.sha256(PROGRAM).hexdigest())
    monkeypatch.setitem(component_module.ASSETS, (sys.platform, platform.machine().lower()), value)
    return value


class System:
    """Processes, Chrome's debugging endpoint and agent-browser, all pretended."""

    def __init__(self, monkeypatch, browser: Browser) -> None:
        self.browser = browser
        self.commands: dict[int, str] = {}  # Live processes.
        self.answers: set[int] = set()  # Debugging ports in use.
        self.holder: int | None = None
        self.pages: list[dict] = []
        self.launched: list[list[str]] = []
        self.suite: list[str] = []
        self.closed: list[str] = []
        self.next_pid = 100
        self.panel_port = 5999
        self.suite_errors: dict[str, str] = {}
        for name in ("spawn", "launch_browser", "command_line", "profile_holder", "wait_for_exit", "end_process"):
            monkeypatch.setattr(osutil, name, getattr(self, name))
        monkeypatch.setattr(osutil, "find_browser", lambda _="": "/chrome")
        monkeypatch.setattr(browser_module, "_port_open", self.port_open)
        monkeypatch.setattr(browser_module.cdp, "command", self.cdp)
        monkeypatch.setattr(browser, "_chrome_json", self.chrome_json)
        monkeypatch.setattr(browser, "_run_suite", self.run_suite)

    def _process(self, command: str) -> int:
        self.next_pid += 1
        self.commands[self.next_pid] = command
        return self.next_pid

    def spawn(self, command, *, env=None, console=False):
        assert console and not any(key.endswith("_PROXY") for key in env)
        pid = self._process(" ".join(command))
        self.browser._relay_file.write_text(json.dumps({"pid": pid, "port": 5000}))
        return pid

    def launch_browser(self, program, arguments):
        self.launched.append(arguments)
        self.holder = self._process(" ".join([program, *arguments]))
        self.answers.add(int(next(item for item in arguments if "debugging-port" in item).split("=")[1]))
        return None

    def command_line(self, pid):
        return self.commands.get(pid, "")

    def profile_holder(self, _):
        return self.holder

    def wait_for_exit(self, pid, _timeout=None):
        return pid not in self.commands

    def end_process(self, pid, marker):
        if pid in self.commands and marker not in self.commands[pid]:
            return False
        self.commands.pop(pid, None)
        self.holder = None if pid == self.holder else self.holder
        return True

    async def port_open(self, port):
        return port == self.panel_port

    async def chrome_json(self, path):
        chrome = self.browser._chrome
        if chrome is None or chrome["port"] not in self.answers:
            return None
        return self.pages if path == "list" else {"webSocketDebuggerUrl": "ws://127.0.0.1:1/devtools/browser/x"}

    def cdp(self, _endpoint, method, **params):
        if method == "Target.createTarget":
            assert params["background"] and params["newWindow"]
            self.pages = [{"id": "T1", "type": "page", "title": "", "url": "about:blank"}]
        elif method == "Browser.close":
            self.closed.append("chrome")
            self.commands.pop(self.holder, None)
            self.holder, self.pages = None, []
            self.answers.clear()
        return {}

    def run_suite(self, name, arguments, _timeout):
        self.suite.append(name)
        if name in self.suite_errors:
            raise browser_module.SuiteError(self.suite_errors.pop(name))
        if name in ("dashboard_stop", "close"):
            self.closed.append(name)
        if name == "dashboard_start":
            self.panel_port += 1
        return {"tab_list": {"tabs": [{"tabId": "t1", "targetId": "T1", "active": True, "keep": "live",
                                       "title": "", "url": "about:blank"}]},
                "dashboard_start": {"port": self.panel_port}}.get(name, {})


@pytest.fixture
def system(monkeypatch, tmp_path, asset) -> System:
    monkeypatch.setattr(browser_module, "MAX_SOCKET_PATH", 1000)  # pytest's directories are long.
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("AGENT_BROWSER_PROVIDER", "someone")
    component = Component(tmp_path / "bin")
    component.path.parent.mkdir(parents=True)
    component.path.write_bytes(PROGRAM)
    return System(monkeypatch, Browser(tmp_path, component, home=tmp_path / "h"))


def restarted(monkeypatch, system: System) -> Browser:
    """The next backend, over the same data directory and processes."""
    old = system.browser
    system.browser = Browser(old._data_dir, old.component, home=old._sockets.parents[1])
    monkeypatch.setattr(system.browser, "_chrome_json", system.chrome_json)
    monkeypatch.setattr(system.browser, "_run_suite", system.run_suite)
    return system.browser


def test_start_and_normal_close(system) -> None:
    async def scenario():
        browser = system.browser
        tabs = await browser.ensure()
        assert [tab["tab"] for tab in tabs] == ["t1"]
        arguments = system.launched[0]
        assert f"--user-data-dir={browser.profile}" in arguments and "--no-startup-window" in arguments
        # Port 0 and automation switches would change what websites see.
        assert "--remote-debugging-port=0" not in arguments
        assert not any("headless" in item or "automation" in item.lower() for item in arguments)
        environment = browser._environment()
        assert "HTTPS_PROXY" not in environment and "AGENT_BROWSER_PROVIDER" not in environment
        status = await browser.status()
        assert (status["state"], status["panel_url"]) == ("running", "http://127.0.0.1:6000/")
        await browser.ensure()
        assert len(system.launched) == 1
        system.closed.clear()
        await browser.stop()
        # agent-browser detaches before Chrome closes.
        assert system.closed == ["dashboard_stop", "close", "chrome"]
        assert system.commands == {} and not browser._record_file.exists()
    asyncio.run(scenario())


def test_next_backend_takes_the_browser_back(monkeypatch, system) -> None:
    async def scenario():
        await system.browser.ensure()
        chrome = system.holder
        system.commands = {chrome: system.commands[chrome]}  # The backend and its relay are gone.
        browser = restarted(monkeypatch, system)
        await browser.recover()
        assert (await browser.status())["state"] == "running"
        assert system.holder == chrome and len(system.launched) == 1

        # Next time it no longer answers: ended by pid, and a new one starts on request only.
        system.commands = {chrome: system.commands[chrome]}
        system.answers.clear()
        browser = restarted(monkeypatch, system)
        await browser.recover()
        assert chrome not in system.commands and len(system.launched) == 1
        await browser.ensure()
        assert len(system.launched) == 2
    asyncio.run(scenario())


def test_unknown_process_on_the_profile_is_left_alone(system) -> None:
    system.commands[42] = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    system.holder = 42

    async def scenario():
        with pytest.raises(Failure) as caught:
            await system.browser.ensure()
        assert caught.value.reason == "profile_in_use" and "42" in caught.value.message
        assert (await system.browser.status())["state"] == "error"
        await system.browser.stop()
    asyncio.run(scenario())
    assert 42 in system.commands and system.launched == []


def test_stop_during_a_start_leaves_nothing(monkeypatch, system) -> None:
    async def scenario():
        async def silent(_):
            return None
        monkeypatch.setattr(system.browser, "_chrome_json", silent)
        task = asyncio.create_task(system.browser.ensure())
        async with asyncio.timeout(10):
            while not system.launched:
                await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await system.browser.stop()
    asyncio.run(scenario())
    assert system.commands == {}


def test_lost_component_comes_back_with_a_new_panel(monkeypatch, system) -> None:
    """A panel that closed its own session goes on showing it as closing, so its address has to change."""
    async def scenario():
        browser = system.browser
        await browser.ensure()
        first = (await browser.status())["panel_url"]
        system.suite_errors["tab_list"] = "session closed"
        await browser.refresh()
        second = (await browser.status())["panel_url"]
        assert first != second and len(system.launched) == 1
        system.panel_port = 0  # Only the panel is gone.
        await browser.refresh()
        assert (await browser.status())["panel_url"] != second

        # No connection for now: said with the reason, and tried again by the next status.
        browser._refreshed = 0
        system.suite_errors |= {"tab_list": "gone", "connect": "refused"}
        assert (await browser.status())["state"] == "error"
        assert (await browser.status())["state"] == "running"
    asyncio.run(scenario())


def test_clear_deletes_the_data_and_nothing_else(system, tmp_path) -> None:
    async def scenario():
        browser = system.browser
        await browser.ensure()
        (browser.profile / "Default").mkdir()
        (browser.profile / "Default/Cookies").write_text("x")
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "kept").touch()
        (browser.profile / "link").symlink_to(outside)
        await browser.clear()
        assert not browser.profile.exists() and not browser.screenshots.exists()
        assert (outside / "kept").exists() and browser.component.path.exists()
        assert system.commands == {} and (await browser.status())["state"] == "stopped"
        await browser.ensure()
        assert (await browser.status())["state"] == "running"
    asyncio.run(scenario())


def test_clear_keeps_data_that_is_in_use_or_elsewhere(monkeypatch, system, tmp_path) -> None:
    async def scenario():
        browser = system.browser
        browser.profile.mkdir()
        system.commands[42] = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        system.holder = 42
        with pytest.raises(Failure, match="42"):
            await browser.clear()
        assert browser.profile.exists() and 42 in system.commands

        system.holder = None
        browser.profile.rmdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        browser.profile.symlink_to(elsewhere)
        monkeypatch.setattr(browser_module, "DELETE_SECONDS", 0)
        with pytest.raises(Failure, match="没有清除干净"):
            await browser.clear()
        assert elsewhere.exists() and not browser.lock.locked()
    asyncio.run(scenario())


@pytest.mark.parametrize(("body", "message"), [
    (PROGRAM[:-1], "不一致"), (b"X" * len(PROGRAM), "不一致"), (PROGRAM + b"more", "不一致"), (None, "下载失败"),
])
def test_bad_download_is_never_used_and_can_be_retried(tmp_path, asset, body, message) -> None:
    replies = [httpx.Response(503) if body is None else httpx.Response(200, content=body),
               httpx.Response(200, content=PROGRAM)]
    component = Component(tmp_path / "bin", transport=httpx.MockTransport(lambda _: replies.pop(0)))
    asyncio.run(component.download())
    assert message in component.error and not component.ready()
    assert not component.path.exists() and list(component.path.parent.iterdir()) == []
    asyncio.run(component.download())
    assert component.ready() and component.error == "" and component.path.read_bytes() == PROGRAM
    # A file changed on disk is not run by the next backend.
    component.path.write_bytes(b"X" * len(PROGRAM))
    assert not Component(tmp_path / "bin").ready()


def test_command_ends_although_the_component_leaves_a_process_running(monkeypatch, tmp_path, asset) -> None:
    """`connect` leaves one behind that keeps the output open; on Windows that blocked the start for good."""
    background = "import os, time; open('pid', 'w').write(str(os.getpid())); time.sleep(60)"
    program = f"""import json, subprocess, sys
json.load(sys.stdin)
subprocess.Popen([sys.executable, "-c", {background!r}])
print(json.dumps({{"structuredContent": {{"response": {{"success": True, "data": {{"text": "中文"}}}}}}}}))
"""
    (tmp_path / "program.py").write_text(program, encoding="utf-8")
    run = subprocess.run
    monkeypatch.setattr(browser_module.subprocess, "run", lambda command, **options: run(
        [sys.executable, str(tmp_path / "program.py"), *command[1:]], **options))
    try:
        started = time.monotonic()
        assert Browser(tmp_path, Component(tmp_path / "bin"))._run_suite("connect", {}, 10) == {"text": "中文"}
        assert time.monotonic() - started < 9
    finally:
        while not (tmp_path / "pid").exists() and time.monotonic() - started < 9:
            time.sleep(0.05)
        os.kill(int((tmp_path / "pid").read_text()), signal.SIGTERM)


def test_end_process_checks_the_owner_first(monkeypatch) -> None:
    monkeypatch.setattr(osutil, "command_line", lambda _: "program our-marker")
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert not osutil.end_process(process.pid, "someone-else")
        assert process.poll() is None
    finally:
        process.kill()
        process.wait()


def test_windows_branches(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(osutil, "WINDOWS", True)
    monkeypatch.setattr(osutil, "MACOS", False)
    calls = []

    def run(command, **options):
        calls.append((command, options))
        return subprocess.CompletedProcess(command, 0, stdout=b"4321")
    monkeypatch.setattr(osutil.subprocess, "run", run)
    # The browser gets its own window; the relay must not show a console.
    assert osutil.launch_browser("chrome.exe", ["--x"]) == 4321
    assert calls[0][0][1].endswith("spawn.py") and calls[0][0][2:] == ["0", "chrome.exe", "--x"]
    osutil.spawn(["python", "relay.py"], console=True)
    assert calls[1][0][2] == str(osutil.CREATE_NO_WINDOW | osutil.DETACHED_PROCESS)
    assert all(options["creationflags"] == osutil.CREATE_NO_WINDOW for _, options in calls)

    monkeypatch.setattr(osutil, "_windows_processes", lambda: [
        {"ProcessId": 1, "CommandLine": None},
        {"ProcessId": 2, "CommandLine": f"chrome.exe --type=renderer --user-data-dir={tmp_path}"},
        {"ProcessId": 3, "CommandLine": f"chrome.exe --user-data-dir={tmp_path} --remote-debugging-port=1"},
    ])
    assert osutil.profile_holder(tmp_path) == 3
    assert osutil.command_line(1) == ""

    for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / name))
    assert osutil.find_browser() is None
    edge = tmp_path / "ProgramFiles/Microsoft/Edge/Application/msedge.exe"
    chrome = tmp_path / "LOCALAPPDATA/Google/Chrome/Application/chrome.exe"
    for program in (edge, chrome):
        program.parent.mkdir(parents=True)
        program.touch()
    assert osutil.find_browser() == str(chrome)
    chrome.unlink()
    assert osutil.find_browser() == str(edge)
