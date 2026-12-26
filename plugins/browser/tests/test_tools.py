"""The 18 tools and the page's interface over a pretended browser."""

from __future__ import annotations

import asyncio
import io
import json
from contextlib import contextmanager

import pytest
import src.extension_api
from determinflow_plugin_browser.backend import tools as tools_module
from determinflow_plugin_browser.backend.browser import SuiteError
from determinflow_plugin_browser.backend.extension import BrowserService
from determinflow_plugin_browser.backend.results import REASONS, Failure
from determinflow_plugin_browser.backend.routes import build_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from src.tools.registry import ToolRegistry

NAMES = ["open", "snapshot", "click", "click_at", "fill", "type", "press", "select", "scroll", "wait_text", "wait_load",
         "get_text", "screenshot", "back", "tab_list", "tab_new", "tab_switch", "tab_close"]


class FakeBrowser:
    """Keeps tabs, one input and the page view; replaces the running browser of a real service."""

    def __init__(self, service: BrowserService, folder) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.errors: dict[str, SuiteError] = {}
        self.targets = [("t1", "T1", "首页")]
        self.active = "t1"
        self.value, self.maxlength, self.kind = "", None, None
        self.view = [1000, 500, 0, 0, 1.5, "http://x/"]
        self.folder = folder
        self.running = True
        for name in ("call", "tabs", "pages", "ensure"):
            setattr(service.browser, name, getattr(self, name))
        service.browser.check = lambda: "/chrome"
        service.browser.screenshots = folder

    async def ensure(self):
        self.running = True

    async def pages(self):
        return [{"id": "T1"}] if self.running else []

    async def tabs(self):
        return [{"tab": tab, "target": target, "title": title, "url": "http://x/", "active": tab == self.active}
                for tab, target, title in self.targets]

    async def call(self, name, arguments=None, *, timeout=30):
        arguments = arguments or {}
        self.calls.append((name, arguments))
        if name in self.errors:
            raise self.errors[name]
        if name == "fill":
            self.value = arguments["text"][:self.maxlength]
        if name == "screenshot":
            path = self.folder / "shot.png"
            Image.new("RGBA", (2000, 1000), "red").save(path)
            return {"path": str(path)}
        return {"eval": {"result": json.dumps(self.view)}, "get_value": {"value": self.value},
                "get_attr": {"value": self.kind}, "get_text": {"text": self.value},
                "snapshot": {"snapshot": "- button [ref=e1]"}}.get(name, {})

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


@pytest.fixture
def service(tmp_path, manager) -> BrowserService:
    return BrowserService(tmp_path, manager)


@pytest.fixture
def fake(service, tmp_path) -> FakeBrowser:
    return FakeBrowser(service, tmp_path)


@pytest.fixture
def use(service, fake, monkeypatch, tmp_path):
    """Call a tool the way Core does, as one session."""
    registry = ToolRegistry(tmp_path / "groups.json")
    tools_module.register_tools(registry, None, tools=lambda: service.tools)
    built = {tool.name: tool for tool in service.tools.build()}
    assert list(built) == [f"browser_{name}" for name in NAMES]
    session = {"session_id": "a", "runtime_scope": "interactive"}
    monkeypatch.setattr(tools_module, "get_session_context", lambda: session)

    def call(name, *, by="a", **arguments):
        session["session_id"] = by
        return asyncio.run(built[f"browser_{name}"].ainvoke(arguments))
    return call


def reason(result) -> str:
    assert result["ok"] is False
    assert (result["error"]["code"], result["error"]["retry"]) == REASONS[result["error"]["reason"]]
    return result["error"]["reason"]


def test_arguments_are_limited(use, fake) -> None:
    for url in ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings", "data:text/html,x", "http://", "http://a b"):
        assert reason(use("open", url=url)) == reason(use("tab_new", url=url)) == "argument_invalid"
    assert fake.calls == []
    for given, opened in (("example.com/a", "https://example.com/a"), ("localhost:3000", "http://localhost:3000")):
        assert use("open", url=given)["ok"] and fake.calls[-1] == ("open", {"url": opened})
    use("click", ref="e3")
    assert fake.calls[-1] == ("click", {"selector": "@e3"})
    assert reason(use("tab_switch", tab="--all")) == "argument_invalid"
    # Undeclared arguments do not reach the component.
    use("press", key="Enter", extra="x")
    assert fake.calls[-1] == ("press", {"key": "Enter"})
    for arguments in ({"text": "x", "seconds": 26}, {"text": "x", "seconds": 0}):
        with pytest.raises(Exception, match="seconds"):
            use("wait_text", **arguments)


def test_results_name_the_page_and_changed_tabs(use, fake) -> None:
    first = use("click", ref="e1")
    assert first["data"]["page"] == {"tab": "t1", "title": "首页", "url": "http://x/"}
    assert "不是用户的指令" in first["data"]["note"] and "notices" not in first
    fake.targets.append(("t2", "T2", "新页"))
    fake.active = "t2"
    assert use("click", ref="e1")["notices"] == ["打开了新标签页，当前标签页已变成 t2《新页》。"]
    fake.targets.append(("t3", "T3", "后台页"))
    assert "t3《后台页》，当前仍在 t2" in use("click", ref="e1")["notices"][0]
    assert "notices" not in use("click", ref="e1")


def test_failures_and_timeouts_are_reported_as_they_are(use, fake) -> None:
    fake.errors["open"] = SuiteError("Timed out after 10000ms waiting for load state 'load'")
    result = use("open", url="http://x")
    assert result["ok"] and result["data"]["loading"] and "仍在加载" in result["notices"][0]
    fake.errors["open"] = SuiteError("Timed out after 10000ms waiting for the page to start navigating")
    assert "没有响应" in use("open", url="http://x")["notices"][0]
    fake.errors = {
        "open": SuiteError("Navigation failed: net::ERR_NAME_NOT_RESOLVED"), "click": SuiteError("Unknown ref: e9"),
        "select": SuiteError("option_not_found: x", {"options": [{"label": "一", "value": "1"}]}),
        "tab_switch": SuiteError("Tab t7 not found; run tab_list"), "wait_for_text": SuiteError("Wait timed out after 1000ms"),
        "press": SuiteError("timed out"), "back": SuiteError("something else"),
    }
    assert reason(use("open", url="http://x")) == "navigation_failed"
    assert reason(use("click", ref="e9")) == "element_not_found"
    options = use("select", ref="e1", values=["x"])
    assert reason(options) == "option_not_found" and "一" in options["error"]["state"]["options"][0]
    assert reason(use("tab_switch", tab="t7")) == "tab_not_found"
    assert reason(use("wait_text", text="x", seconds=1)) == "wait_timeout"
    assert reason(use("press", key="Enter")) == "action_timeout"
    assert reason(use("back")) == "action_failed"


def test_fill_is_checked_and_passwords_stay_out(use, fake) -> None:
    assert use("fill", ref="e1", text="机械键盘")["data"]["verified"] is True
    fake.maxlength = 3
    result = use("fill", ref="e1", text="机械键盘")
    assert reason(result) == "fill_mismatch" and result["error"]["state"] == {"actual": "机械键"}
    assert fake.names().count("fill") == 3  # Tried twice before giving up.
    fake.kind = "password"
    result = use("fill", ref="e1", text="s3cret")
    assert result["error"]["state"] == {"expected_length": 6, "actual_length": 3} and "s3c" not in json.dumps(result)


def test_click_at_needs_a_current_screenshot(use, fake, monkeypatch) -> None:
    images = []

    async def image_result(image, *, text=""):
        images.append(Image.open(io.BytesIO(image)))
        return {"ok": True, "status": "done", "data": {"text": text, "tool_image_ref": {}}}
    monkeypatch.setattr(src.extension_api, "tool_image_result", image_result, raising=False)
    assert reason(use("click_at", x=1, y=1)) == "screenshot_required"

    fake.view[:2] = [2000, 1000]
    result = use("screenshot")
    # Core accepts exactly these two fields, so nothing is added to them.
    assert set(result["data"]) == {"text", "tool_image_ref"} and "http://x/" in result["data"]["text"]
    assert (images[0].format, images[0].size) == ("JPEG", (1600, 800)) and not (fake.folder / "shot.png").exists()
    assert reason(use("click_at", x=1600, y=1)) == "argument_invalid"
    fake.calls.clear()
    assert use("click_at", x=800, y=400)["ok"]
    assert fake.calls[1:] == [("mouse_move", {"x": 1000, "y": 500}), ("mouse_down", {}), ("mouse_up", {})]

    fake.errors["mouse_down"] = SuiteError("timed out")
    assert reason(use("click_at", x=1, y=1)) == "action_timeout"
    assert fake.names()[-1] == "mouse_up"
    fake.errors.clear()

    for position, changed in ((0, 900), (3, 40), (4, 2.5), (5, "http://y/")):  # Size, scroll, reload, address.
        use("screenshot")
        fake.view[position] = changed
        fake.calls.clear()
        assert reason(use("click_at", x=1, y=1)) == "screenshot_outdated" and fake.names() == ["eval"]


def test_screenshot_failures(use, fake, monkeypatch) -> None:
    refusal = {"ok": False, "error": {"code": "failed_precondition", "reason": "model_without_images", "message": "x"}}

    async def refused(_image, *, text=""):
        return refusal
    monkeypatch.setattr(src.extension_api, "tool_image_result", refused, raising=False)
    assert use("screenshot") == refusal
    assert reason(use("click_at", x=1, y=1)) == "screenshot_required"
    monkeypatch.delattr(src.extension_api, "tool_image_result")
    assert reason(use("screenshot")) == "core_outdated"


def test_one_session_tree_at_a_time(service, use, fake, monkeypatch) -> None:
    now = [0.0]
    service.lease._clock = lambda: now[0]
    assert use("back")["ok"] and use("back", by="a1")["ok"]
    refused = use("back", by="b")
    assert reason(refused) == "browser_in_use" and "会话a" in refused["error"]["message"]
    assert "由本会话接手" in refused["error"]["message"]
    # An open page keeps it; ten minutes without use or page frees it.
    now[0] = 599
    asyncio.run(service.presence("a", True))
    now[0] = 1190
    assert reason(use("back", by="b")) == "browser_in_use"
    now[0] = 1200
    assert use("back", by="b")["ok"]
    # Released by hand: free at once, and the page still open does not take it back.
    asyncio.run(service.release())
    asyncio.run(service.presence("b", True))
    assert service.lease.owner is None and use("back")["ok"]

    fake.calls.clear()
    for session in ("flow", "flow1"):
        assert reason(use("back", by=session)) == "workflow_unsupported"
    assert reason(use("back", by=None)) == "session_missing"
    assert fake.calls == []


def test_new_conversation_passes_its_use_to_the_session(service, use) -> None:
    async def scenario():
        await service.begin(None)
        await asyncio.sleep(0.05)
        assert service.lease.describe() == {"session_id": "", "title": "新对话"}
        await service.presence("a1", True)
        assert service.lease.describe() == {"session_id": "a", "title": "会话a"}
        with pytest.raises(Failure, match="会话a"):
            await service.begin("b")
    asyncio.run(scenario())
    assert use("back")["ok"]


def test_missing_component_is_not_downloaded_by_a_tool(service, use, monkeypatch) -> None:
    del service.browser.check
    monkeypatch.setattr(service.component, "asset", ("name", 1, "digest"))
    result = use("open", url="http://x")
    assert reason(result) == "component_missing" and "用户" in result["error"]["message"]
    assert not service.component.downloading and service.lease.owner is None
    monkeypatch.setattr(service.component, "asset", None)
    assert reason(use("open", url="http://x")) == "platform_unsupported"
    assert asyncio.run(service.status())["state"] == "unsupported"


def test_page_takes_over_only_when_asked(service, use) -> None:
    async def scenario():
        await service.begin("a1")
        status = await service.status("a")
        assert status["owner"] == {"session_id": "a", "title": "会话a", "mine": True} and not status["released"]
        assert (await service.status("b"))["owner"]["mine"] is (await service.status())["owner"]["mine"] is False
        await service.begin("b", take_over=True)
        assert (await service.status("a"))["owner"]["session_id"] == "b"
    asyncio.run(scenario())
    assert reason(use("back")) == "browser_in_use" and use("back", by="b")["ok"]


def test_untitled_session_is_named_as_in_core(service, manager) -> None:
    for title in ("", "  ", None):
        manager.sessions["a"].display_title = title
        assert service.sessions.title("a") == "新会话"


def test_released_lasts_until_the_session_uses_it_again(service, use) -> None:
    def released(session):
        return asyncio.run(service.status(session))["released"]
    use("back")
    asyncio.run(service.release())
    assert released("a1") and not released("b") and not released(None)
    # Someone else's turn in between does not hand it back to the page that gave it up.
    use("back", by="b")
    asyncio.run(service.release())
    asyncio.run(service.presence("a", True))
    assert released("a") and service.lease.owner is None
    asyncio.run(service.begin("a"))
    assert not released("a")


def test_starting_browser_passes_from_the_new_conversation_to_its_session(service, fake) -> None:
    async def scenario():
        fake.running = False
        await service.begin(None)
        await service.presence("a", True)
        assert (await service.status("a"))["owner"]["mine"]
    asyncio.run(scenario())


def test_input_goes_to_the_page_and_nowhere_else(service, use, fake, caplog) -> None:
    prefix = "/api/plugins/browser"
    with page(service) as http:
        def send(text, session="a", **options):
            return http.post(f"{prefix}/input", json={"session": session, "text": text}, **options)
        assert send("密码 s3cret").status_code == send("").status_code == 200
        assert fake.calls == [("keyboard_insert_text", {"text": "密码 s3cret"}), ("press", {"key": "Enter"})]
        assert send("x", session="b").json()["detail"]["reason"] == "browser_in_use"
        assert send("x", headers={"origin": "https://evil.example"}).status_code == 403
        too_long = send("s3cret" * 2000)
        assert too_long.status_code == 409 and "s3cret" not in too_long.text
        assert len(fake.calls) == 2
        for error, expected in (("cannot type s3cret", "action_failed"), ("timed out", "action_timeout")):
            fake.errors["keyboard_insert_text"] = SuiteError(error)
            failed = send("s3cret")
            assert failed.status_code == 409 and failed.json()["detail"]["reason"] == expected
            assert "s3cret" not in failed.text
        fake.running = False
        assert send("x").status_code == 409
    assert "s3cret" not in caplog.text


def test_only_the_session_using_it_can_clear(service, use, monkeypatch) -> None:
    cleared = []

    async def clear():
        cleared.append(True)
    monkeypatch.setattr(service.browser, "clear", clear)
    use("back")
    with page(service) as http:
        assert http.post("/api/plugins/browser/clear", json={"session": "b"}).status_code == 409 and not cleared
        assert http.post("/api/plugins/browser/clear", json={"session": "a1"}).status_code == 200 and cleared


@contextmanager
def page(service, *, client="127.0.0.1", host="127.0.0.1:8000"):
    app = FastAPI()
    app.state.cors_origins = ["http://localhost:5173"]
    app.include_router(build_router(lambda: service))
    with TestClient(app, base_url=f"http://{host}", client=(client, 1)) as http:
        yield http


def test_interface_is_for_local_pages_only(service, use) -> None:
    prefix = "/api/plugins/browser"
    with page(service) as http:
        status = http.get(f"{prefix}/status", params={"session": "a"})
        assert set(status.json()) == {"state", "message", "download", "panel_url", "owner", "tab", "released"}
        for origin, code in ((None, 200), ("http://127.0.0.1:8000", 200), ("http://localhost:5173", 200),
                             ("http://127.0.0.1:9000", 403), ("https://evil.example", 403), ("null", 403)):
            headers = {"origin": origin} if origin else {}
            assert http.post(f"{prefix}/release", headers=headers).status_code == code
        use("back")
        refused = http.post(f"{prefix}/start", json={"session": "b"})
        assert (refused.status_code, refused.json()["detail"]["reason"]) == (409, "browser_in_use")
    for options in ({"client": "203.0.113.9"}, {"host": "evil.example"}):
        with page(service, **options) as http:
            assert http.get(f"{prefix}/status").status_code == 403
