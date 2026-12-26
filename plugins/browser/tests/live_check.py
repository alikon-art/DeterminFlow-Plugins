"""Real-browser check, run by hand on macOS or Windows; pytest does not collect it.

    python live_check.py <agent-browser program> <empty working directory> [--raise-window]

It needs httpx, pydantic, langchain-core, websockets and Pillow. Core is optional: with AI_COMPANY_CORE_ROOT
set, screenshots go through the real ``tool_image_result``, otherwise through a stand-in. It uses its own
profile and never touches the user's Chrome. ``--raise-window`` also checks the button that brings the real
window to the front, which takes the user's focus.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))
CORE_ROOT = os.environ.get("AI_COMPANY_CORE_ROOT")
CONTEXT = {"session_id": "live-check", "runtime_scope": "interactive", "model_id": "none:none"}
IMAGES: list[bytes] = []

if CORE_ROOT:
    sys.path.insert(0, CORE_ROOT)
    # Core stores the screenshots; keep them out of the user's data.
    os.environ["DETERMINFLOW_DATA_DIR"] = str(Path(sys.argv[2]).resolve() / "core-data")
    from src.session.context import set_session_context
    set_session_context(**CONTEXT)
else:
    async def _image_result(image: bytes, *, text: str = "") -> dict:
        IMAGES.append(image)
        return {"ok": True, "status": "done", "data": {"text": text, "tool_image_ref": {"size": len(image)}}}
    for name, members in {"src": {}, "src.session": {}, "src.session.context": {"get_session_context": lambda: CONTEXT},
                          "src.extension_api": {"tool_image_result": _image_result}}.items():
        sys.modules[name] = types.ModuleType(name)
        vars(sys.modules[name]).update(members)

from determinflow_plugin_browser.backend import osutil  # noqa: E402
from determinflow_plugin_browser.backend.browser import Browser  # noqa: E402
from determinflow_plugin_browser.backend.component import Component  # noqa: E402
from determinflow_plugin_browser.backend.lease import Lease, Sessions  # noqa: E402
from determinflow_plugin_browser.backend.tools import DESCRIPTIONS, BrowserTools  # noqa: E402

PAGES = {
    "/a.html": """<!doctype html><meta charset=utf-8><title>甲页</title><h1>第一页</h1>
<a href="/b.html" target="_blank">新标签</a> <button onclick="this.textContent='点到了'">按钮</button>
<input aria-label="普通框"><input aria-label="短框" maxlength="3"><input type="password" aria-label="密码">
<div contenteditable role="textbox" aria-label="编辑区" style="width:200px;height:30px"></div>
<select aria-label="下拉"><option value="1">一</option><option value="2">二</option></select>
<canvas id="c" width="300" height="200" style="position:absolute;left:400px;top:300px;background:#06c"></canvas>
<div style="height:3000px"></div><script>window.hits=[];for(const t of ['mousedown','mouseup','click'])
c.addEventListener(t,e=>hits.push([t,Math.round(e.offsetX),Math.round(e.offsetY),e.isTrusted]));
setTimeout(()=>document.body.append('晚到的文字'),600)</script>""",
    "/b.html": "<!doctype html><meta charset=utf-8><title>乙页</title><h1>第二页</h1>",
    "/slow.html": "<!doctype html><meta charset=utf-8><title>慢页</title><p>正文</p><img src='/slow.png'>",
    "/cookie.html": "<!doctype html><title>cookie</title><script>document.cookie='kept=yes;max-age=99999'</script>",
}
failures: list[str] = []
last_step = "开始"


def report(name: str, passed: bool, detail: object = "") -> None:
    global last_step
    print(("通过  " if passed else "失败  ") + name + (f"  {detail}" if detail != "" else ""), flush=True)
    last_step = name
    if not passed:
        failures.append(name)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/slow.png":
            time.sleep(14)
        body = PAGES.get(self.path, "").encode()
        with contextlib.suppress(OSError):
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


def front() -> int | None:
    current = osutil.front()
    return current[0] if current else None


class FrontWatch:
    """Counts how long the checked browser was the front application, and after which step it got there."""

    def __init__(self) -> None:
        self.pid: int | None = None
        self.seconds = 0.0
        self.since: list[str] = []
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        last, previous = time.monotonic(), None
        while True:
            current = front()
            hit = current == self.pid and self.pid is not None
            if hit and previous != current:
                self.since.append(last_step)
            previous = current
            now = time.monotonic()
            self.seconds += now - last if hit else 0
            last = now
            time.sleep(0.05)

    def take(self) -> tuple[float, str]:
        seconds, since = round(self.seconds, 2), self.since
        self.seconds, self.since = 0.0, []
        return seconds, f"在前台 {seconds} 秒" + (f"，出现在这些步骤之后：{'、'.join(since)}" if since else "")


def make(suite: Path, work: Path) -> tuple[Browser, BrowserTools]:
    data = work / "data"
    component = Component(data / "bin")
    if not component.path.exists():
        component.path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(suite, component.path)
        component.path.chmod(0o700)
    session = types.SimpleNamespace(parent_id=None, runtime_scope="interactive", display_title="真机检查")
    sessions = Sessions(types.SimpleNamespace(sessions={"live-check": session}, get_session=lambda _: None))
    browser = Browser(data, component, home=Path(os.environ["LIVE_CHECK_HOME"]))
    return browser, BrowserTools(browser, Lease(sessions), sessions)


def pids(browser: Browser) -> dict[str, int]:
    found = {"chrome": browser._chrome["pid"], "relay": browser._read(browser._relay_file)["pid"]}
    for name in ("df", "dashboard"):
        found[name] = int((browser._sockets / f"{name}.pid").read_text())
    return found


def alive(processes: dict[str, int], seconds: float = 12) -> list[str]:
    deadline = time.monotonic() + seconds
    while (left := [name for name, pid in processes.items() if osutil.is_alive(pid)]) and time.monotonic() < deadline:
        time.sleep(0.1)
    return left


async def backend(suite: Path, work: Path, url: str) -> None:
    """Stand-in for the backend that is about to be killed."""
    browser, tools = make(suite, work)
    result = await tools.open(url)
    print(json.dumps({"ok": result["ok"], "pids": pids(browser)}), flush=True)
    await asyncio.sleep(600)


def killed_backend(suite: Path, work: Path, url: str, *, relay_too: bool = False) -> dict[str, int]:
    process = subprocess.Popen([sys.executable, __file__, str(suite), str(work), "--backend", url],
                               stdout=subprocess.PIPE, creationflags=osutil.CREATE_NO_WINDOW if osutil.WINDOWS else 0)
    started = json.loads(process.stdout.readline())
    time.sleep(1)
    if relay_too:  # On Windows the installer ends every process with the backend's name, so the relay as well.
        os.kill(started["pids"]["relay"], getattr(signal, "SIGKILL", signal.SIGTERM))
    if osutil.WINDOWS:  # The way the desktop shell ends the backend.
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    else:
        process.kill()
    process.wait()
    return started["pids"]


async def refused(url: str, **options) -> bool:
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus
    try:
        async with connect(url, proxy=None, **options):
            return False
    except InvalidStatus:
        return True


async def main(suite: Path, work: Path, raise_window: bool) -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{server.server_port}"
    watch = FrontWatch()
    browser, tools = make(suite, work)
    used: set[str] = set()
    browsers = [browser]

    async def use(name: str, *arguments, **options) -> dict:
        used.add(name)
        return await getattr(tools, name)(*arguments, **options)

    async def script(source: str):
        return (await browser.call("eval", {"script": source}))["result"]

    try:
        started = time.monotonic()
        await browser.ensure()
        watch.pid = browser._chrome["pid"]
        running = pids(browser)
        report("启动并接上套件", (await browser.status())["state"] == "running", f"{time.monotonic() - started:.1f} 秒 {running}")

        opened = await use("open", f"{site}/a.html")
        report("open", opened["ok"] and opened["data"]["page"]["title"] == "甲页" and not opened["data"]["loading"])
        features = json.loads(await script(
            "JSON.stringify([navigator.webdriver,navigator.userAgent,document.visibilityState,outerWidth,outerHeight])"))
        report("特征", features[0] is False and "Headless" not in features[1] and features[2] == "visible", features)
        snapshot = await use("snapshot")
        tree = snapshot["data"]["snapshot"]
        refs = {label: next(line for line in tree.splitlines() if f'"{label}"' in line).split("ref=")[1].split("]")[0].split(",")[0]
                for label in ("新标签", "按钮", "普通框", "短框", "密码", "编辑区", "下拉")}
        report("snapshot", len(refs) == 7)
        report("click", (await use("click", refs["按钮"]))["ok"] and await script("document.querySelector('button').textContent") == "点到了")
        filled = [(await use("fill", refs[label], "机械键盘"))["ok"] for label in ("普通框", "密码", "编辑区")]
        short = await use("fill", refs["短框"], "机械键盘")
        report("fill", all(filled) and short.get("error", {}).get("state") == {"actual": "机械键"}, short.get("error"))
        await use("type", "X", ref=refs["普通框"])
        await use("press", "Backspace")
        await use("type", "Y")
        report("type、press", await script("document.querySelector('input').value") == "机械键盘Y")
        report("select", (await use("select", refs["下拉"], ["二"]))["ok"] and await script("document.querySelector('select').value") == "2")
        report("wait_text、wait_load", (await use("wait_text", "晚到的文字"))["ok"] and (await use("wait_load"))["ok"]
               and (await tools.wait_text("没有这段", 1))["error"]["reason"] == "wait_timeout")
        report("get_text", "第一页" in (await use("get_text"))["data"]["text"])
        early = await use("click_at", 5, 5)
        shot = await use("screenshot")
        report("screenshot", shot["ok"] and not list(browser.screenshots.iterdir()), shot.get("data") or shot)
        if shot["ok"]:
            view = tools._shot
            clicked = await use("click_at", 450 * view.width / view.view[0], 350 * view.height / view.view[1])
            hits = json.loads(await script("JSON.stringify(hits)"))
            report("click_at", clicked["ok"] and [hit[0] for hit in hits] == ["mousedown", "mouseup", "click"]
                   and all(abs(hit[1] - 50) <= 1 and abs(hit[2] - 50) <= 1 and hit[3] for hit in hits), hits)
        scrolled = await use("scroll", "down", 500)
        report("scroll", scrolled["ok"] and await script("scrollY") == 500)
        report("click_at 拒绝条件", early["error"]["reason"] == "screenshot_required"
               and (await tools.click_at(5, 5))["error"]["reason"] in ("screenshot_outdated", "screenshot_required"))
        new = await use("tab_new", f"{site}/b.html")
        listed = await use("tab_list")
        report("tab_new、tab_list", new["data"]["page"]["title"] == "乙页" and len(listed["data"]["tabs"]) == 2)
        await tools.open(f"{site}/a.html")
        report("back", (await use("back"))["data"]["page"]["url"].endswith("/b.html"))
        first, second = (tab["tab"] for tab in listed["data"]["tabs"])
        switched = await use("tab_switch", first)
        visible = await script("document.visibilityState")
        report("tab_switch 后仍是活动状态", switched["data"]["page"]["title"] == "甲页" and visible == "visible")
        report("tab_close", (await use("tab_close", second))["ok"] and len((await tools.tab_list())["data"]["tabs"]) == 1)
        slow = await tools.open(f"{site}/slow.html")
        report("open 超时如实说明", slow["ok"] and slow["data"]["loading"] and slow["data"]["page"]["title"] == "慢页", slow.get("notices"))
        report("18 个工具都用过", used == set(DESCRIPTIONS), sorted(set(DESCRIPTIONS) - used) or "")

        endpoint = f"ws://127.0.0.1:{browser._read(browser._relay_file)['port']}/{browser._chrome['endpoint'].split('/', 3)[3]}"
        report("转发拒绝网页来源和错误地址", await refused(endpoint, origin="http://127.0.0.1:1") and await refused(endpoint[:-3]))
        from determinflow_plugin_browser.backend import cdp
        answer = await asyncio.to_thread(cdp.command, endpoint, "Target.activateTarget", targetId=browser.tab["target"])
        time.sleep(0.5)
        seconds, detail = watch.take()
        report("转发拦下激活指令", answer == {}, answer or "")
        report("到这里为止没有抢前台（期间不要点它的窗口）", seconds == 0, detail)

        await tools.open(f"{site}/a.html")
        popup = await tools.click("a[target=_blank]")
        await asyncio.sleep(1.5)
        report("网页自己开新标签页后切回", front() != watch.pid and "打开了新标签页" in " ".join(popup.get("notices", [])),
               f"{watch.take()[1]} {popup.get('notices')}")

        for name in ("df", "relay"):
            osutil.end_process(pids(browser)[name], "")
            report(f"强杀{'套件' if name == 'df' else '转发'}后恢复", (await tools.snapshot())["ok"] and pids(browser)["chrome"] == running["chrome"])
        if raise_window:
            await browser.focus()
            await asyncio.sleep(1)
            report("唤起真实窗口", front() == watch.pid)

        running = pids(browser)
        await browser.stop()
        report("关闭后无残留", not alive(running, 3), alive(running, 0) or "")

        running = killed_backend(suite, work, f"{site}/cookie.html")
        report("强杀后端后全部退出", not (left := alive(running)), left or "")
        browser, tools = make(suite, work)
        browsers.append(browser)
        await tools.open(f"{site}/b.html")
        report("刚写入的 Cookie 还在", await script("document.cookie") == "kept=yes")

        await browser.stop()

        running = killed_backend(suite, work, f"{site}/b.html", relay_too=True)
        report("后端和转发一起被杀，Chrome 还在", osutil.is_alive(running["chrome"]) and not osutil.is_alive(running["relay"]))
        browser, tools = make(suite, work)
        browsers.append(browser)
        await browser.recover()
        report("下次启动接回同一个浏览器", bool(browser._chrome) and browser._chrome["pid"] == running["chrome"]
               and (await tools.snapshot())["ok"])
        running = pids(browser)
        await browser.stop()
        report("再次关闭后无残留", not alive(running, 3))
    finally:
        for item in browsers:
            await item.stop()
        server.shutdown()


if __name__ == "__main__":
    suite_path, work_path = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    work_path.mkdir(parents=True, exist_ok=True)
    if "--backend" in sys.argv:
        asyncio.run(backend(suite_path, work_path, sys.argv[sys.argv.index("--backend") + 1]))
    else:
        with tempfile.TemporaryDirectory(prefix="dfb-", ignore_cleanup_errors=True) as home:
            os.environ["LIVE_CHECK_HOME"] = home
            started_at = time.monotonic()
            asyncio.run(main(suite_path, work_path, "--raise-window" in sys.argv))
        print(f"{'有失败：' + '、'.join(failures) if failures else '全部通过'}，用时 {time.monotonic() - started_at:.0f} 秒")
        raise SystemExit(bool(failures))
