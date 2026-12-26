"""Everything that differs between macOS and Windows. Also imported by the standalone relay."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

WINDOWS = sys.platform == "win32"
MACOS = sys.platform == "darwin"
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 258


def _output(*command: str) -> str:
    result = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=20,
                            creationflags=CREATE_NO_WINDOW if WINDOWS else 0)
    return result.stdout.decode("utf-8", "replace")


def find_browser(configured: str = "") -> str | None:
    """The configured program, else an installed Chrome, else Edge on Windows."""
    if configured:
        candidates = [Path(configured).expanduser()]
    elif MACOS:
        candidates = [root / "Google Chrome.app" for root in (Path("/Applications"), Path.home() / "Applications")]
    else:
        roots = [Path(os.environ[name]) for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
                 if os.environ.get(name)]
        candidates = [root / program for program in (
            Path("Google/Chrome/Application/chrome.exe"), Path("Microsoft/Edge/Application/msedge.exe"),
        ) for root in roots]
    return next((str(path) for path in candidates if path.exists()), None)


def spawn(command: list[str], *, env: dict[str, str] | None = None, console: bool = False) -> int:
    """Start a process outside the backend's process tree and return its pid.

    The desktop shell on Windows ends the backend with ``taskkill /T``. A parent that has already
    exited takes the new process out of that tree.
    """
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS if WINDOWS and console else 0
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("spawn.py")), str(flags), *command],
        env=env, capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=True,
        creationflags=CREATE_NO_WINDOW if WINDOWS else 0,
    )
    return int(result.stdout)


def launch_browser(browser: str, arguments: list[str]) -> int | None:
    """Start the browser in the background. macOS does not report its pid."""
    if MACOS:
        # LaunchServices needs the bundle; a configured path may name the program inside it.
        bundle = next((path for path in (Path(browser), *Path(browser).parents) if path.suffix == ".app"), None)
        if bundle is not None:
            subprocess.run(["open", "-g", "-n", "-a", str(bundle), "--args", *arguments], check=True, timeout=30)
            return None
    return spawn([browser, *arguments])


def _windows_processes() -> list[dict]:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    listing = _output(
        rf"{root}\System32\WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-Command",
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-CimInstance Win32_Process | select ProcessId,CommandLine | ConvertTo-Json -Compress",
    )
    return json.loads(listing or "[]")


def command_line(pid: int) -> str:
    if WINDOWS:
        return next((item["CommandLine"] or "" for item in _windows_processes() if item["ProcessId"] == pid), "")
    return _output("ps", "-ww", "-p", str(pid), "-o", "command=").strip()


def profile_holder(profile: Path) -> int | None:
    """The live browser main process that has this profile open."""
    if WINDOWS:
        return next((item["ProcessId"] for item in _windows_processes()
                     if f"--user-data-dir={profile}" in (item["CommandLine"] or "")
                     and "--type=" not in item["CommandLine"]), None)
    lock = profile / "SingletonLock"
    try:
        pid = int(os.readlink(lock).rsplit("-", 1)[-1])
    except (OSError, ValueError):
        return None
    command = command_line(pid) if is_alive(pid) else ""
    if f"--user-data-dir={profile}" in command or re.search(r"chrom|edge", command, re.IGNORECASE):
        return pid
    # Left by a crash; the pid is gone or now belongs to something else.
    lock.unlink(missing_ok=True)
    return None


def _kernel32():
    import ctypes

    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    return kernel


def is_alive(pid: int) -> bool:
    if WINDOWS:
        kernel = _kernel32()
        handle = kernel.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_for_exit(pid: int, timeout: float | None = None) -> bool:
    """Block until the process is gone; False when it outlives the timeout."""
    if WINDOWS:
        kernel = _kernel32()
        handle = kernel.OpenProcess(_SYNCHRONIZE, False, pid)
        if not handle:
            return True
        try:
            milliseconds = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
            return kernel.WaitForSingleObject(handle, milliseconds) != _WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    deadline = None if timeout is None else time.monotonic() + timeout
    while is_alive(pid):
        if deadline is not None and time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def end_process(pid: int, marker: str) -> bool:
    """End one process by pid, only while its command line still carries our marker."""
    for sign in (signal.SIGTERM, signal.SIGTERM if WINDOWS else signal.SIGKILL):
        if not is_alive(pid):
            return True
        if marker not in command_line(pid):
            return False
        try:
            os.kill(pid, sign)
        except OSError:
            pass
        if wait_for_exit(pid, 4):
            return True
    return False


def _user32():
    import ctypes
    from ctypes import wintypes

    user = ctypes.windll.user32
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    for name in ("SetForegroundWindow", "IsIconic", "IsWindowVisible"):
        getattr(user, name).argtypes = [wintypes.HWND]
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    return user


def _window_pid(user, window: int) -> int:
    import ctypes

    value = ctypes.c_uint32()
    user.GetWindowThreadProcessId(window, ctypes.byref(value))
    return value.value


def front() -> tuple[int, int] | None:
    """What the user is in: (pid, value for ``activate``)."""
    if WINDOWS:
        user = _user32()
        window = user.GetForegroundWindow()
        return (_window_pid(user, window), window) if window else None
    found = re.search(r"(\d+)\s*$", _output("lsappinfo", "info", "-only", "pid", _output("lsappinfo", "front").strip()))
    return (int(found[1]), int(found[1])) if found else None


def activate(target: int) -> None:
    """Bring back what ``front`` reported."""
    if not WINDOWS:
        _output("osascript", "-l", "JavaScript", "-e",
                "ObjC.import('AppKit');$.NSRunningApplication"
                f".runningApplicationWithProcessIdentifier({int(target)}).activateWithOptions(2)")
        return
    import ctypes

    user = _user32()
    # Windows lets only the process with the latest input choose the front window. A mouse event that
    # moves and presses nothing is enough: INPUT is 40 zero bytes on 64-bit Windows.
    user.SendInput(1, ctypes.create_string_buffer(40), 40)
    if user.IsIconic(target):
        user.ShowWindow(target, 9)  # SW_RESTORE
    user.SetForegroundWindow(target)


def raise_window(pid: int) -> None:
    """Windows: Chrome cannot raise its own window from the background."""
    import ctypes
    from ctypes import wintypes

    user = _user32()
    windows: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(window, _):
        name = ctypes.create_unicode_buffer(64)
        user.GetClassNameW(window, name, 64)
        if user.IsWindowVisible(window) and _window_pid(user, window) == pid and name.value == "Chrome_WidgetWin_1":
            windows.append(window)
        return True

    user.EnumWindows(collect, 0)
    if windows:
        activate(windows[0])
