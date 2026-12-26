from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from determinflow_plugin_browser.backend.extension import create_extension
from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.extension_api import ExtensionManifest
from src.extension_api.registrar import ExtensionContributions, ExtensionRegistrar
from src.extension_host.plugin_preflight import validate_plugin_checkout

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ExtensionManifest(extension_id="browser", name="浏览器", version="0.1.0")


def test_manifest_preflight_and_catalog() -> None:
    raw = tomllib.loads((PLUGIN_ROOT / "extension.toml").read_text(encoding="utf-8"))
    assert raw["extension"]["capabilities"] == ["api.routes", "agent.tools"]
    validated = validate_plugin_checkout("browser", PLUGIN_ROOT)
    assert (validated.extension_id, validated.version) == ("browser", "0.1.0")
    # The desktop package carries these; other versions would be installed next to them.
    assert (PLUGIN_ROOT / "requirements.txt").read_text().split() == [
        "httpx==0.28.1", "Pillow==12.3.0", "websockets==15.0.1"]
    assert validated.right_pane.icon == "globe" and not validated.page.show_in_details
    assert (PLUGIN_ROOT / validated.page.static_dir / validated.page.entrypoint).is_file()
    catalog = tomllib.loads((PLUGIN_ROOT.parents[1] / "plugin-repository.toml").read_text(encoding="utf-8"))
    assert {"id": "browser", "subdirectory": "plugins/browser"} in catalog["plugins"]


def _registered():
    contributions = ExtensionContributions()
    extension = create_extension()
    extension.register(ExtensionRegistrar(MANIFEST, contributions))
    return extension, [value for values in vars(contributions).values() if isinstance(values, list) for item in values
                       for value in (item if isinstance(item, tuple) else (item,)) if hasattr(value, "routes")]


def test_register_only_declares_routes_and_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args, **_kwargs):
        raise AssertionError("register() must not start anything")

    monkeypatch.setattr(subprocess, "run", fail)
    _, routers = _registered()
    assert {(route.path, *route.methods) for router in routers for route in router.routes} == {
        ("/api/plugins/browser/status", "GET"),
        *((f"/api/plugins/browser/{name}", "POST") for name in (
            "download", "start", "presence", "release", "focus", "input", "clear")),
    }


def test_start_and_repeated_stop(tmp_path: Path, manager) -> None:
    extension, [router] = _registered()
    services = {"plugin_config": {}, "plugin_data_dir": str(tmp_path / "data")}
    runtime = SimpleNamespace(session_manager=manager, get_service=lambda name, default=None: services.get(name, default))
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 1)) as http:
        assert http.get("/api/plugins/browser/status").status_code == 503
        http.portal.call(extension.start, runtime)
        # Linux is not supported; elsewhere the component is still missing.
        assert http.get("/api/plugins/browser/status").json()["state"] in ("unsupported", "not_downloaded")
        http.portal.call(extension.stop)
        http.portal.call(extension.stop)
        assert http.get("/api/plugins/browser/status").status_code == 503
