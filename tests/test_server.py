"""Tests for the MCP glue: env handling, the error guard, tool registration."""
from __future__ import annotations

import asyncio

import pytest
import requests

import jdownloader_mcp.server as server
from jdownloader_mcp.client import JDError
from myjdapi import MYJDException
from yt_dlp.utils import DownloadError

EXPECTED_TOOLS = {
    # v0.1 lifecycle
    "add_links", "add_container",
    "list_linkgrabber", "list_downloads", "status", "wait_for",
    "move_to_downloads", "control_downloads", "force_start",
    "set_priority", "set_enabled",
    "get_directories", "set_download_dir", "set_extraction",
    "remove", "reset",
    "raw_action",
    # v0.2 additions
    "download", "check_availability", "find",
    "list_accounts", "list_premium_hosters", "add_account",
    "remove_accounts", "set_account_enabled", "refresh_accounts",
    "get_storage_info", "restart_jd",
    "get_speed_limit", "set_speed_limit",
    "list_captchas", "get_captcha", "answer_captcha",
    "reconnect",
    # v0.3 tier A/B/C
    "get_config", "list_config", "set_config",
    "clear_linkgrabber", "restore_linkgrabber", "clean_downloads",
    "diagnose_queue", "monitor", "wait_for_change", "recommend", "update_jd",
    "get_variants", "set_variant", "rename", "move_to_new_package",
    "get_download_urls", "list_extensions", "set_extension_enabled",
    "list_dialogs", "get_dialog", "answer_dialog",
    "list_basic_auth", "add_basic_auth", "remove_basic_auth",
    "set_account_credentials", "get_premium_hoster_url",
    # yt-dlp backend
    "ytdlp_download", "smart_download",
}


def test_all_tools_registered():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert names == EXPECTED_TOOLS


def test_get_client_missing_env_raises(monkeypatch):
    server._client = None
    for var in ("MYJD_EMAIL", "MYJD_PASSWORD", "MYJD_DEVICE"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(JDError) as ei:
        server._get_client()
    assert "MYJD_EMAIL" in str(ei.value)


def test_get_client_builds_when_env_present(monkeypatch):
    server._client = None
    monkeypatch.setenv("MYJD_EMAIL", "e")
    monkeypatch.setenv("MYJD_PASSWORD", "p")
    monkeypatch.setenv("MYJD_DEVICE", "d")
    c = server._get_client()
    assert c._device_name == "d"
    server._client = None  # don't leak into other tests


def test_run_wraps_success():
    assert server._run(lambda: 42) == {"ok": True, "result": 42}


def test_run_wraps_jderror():
    out = server._run(lambda: (_ for _ in ()).throw(JDError("boom")))
    assert out == {"ok": False, "error": "boom"}


def test_run_wraps_myjd_exception():
    out = server._run(lambda: (_ for _ in ()).throw(MYJDException("api down")))
    assert out["ok"] is False and "api down" in out["error"]


def test_run_wraps_network_error():
    # myjdapi's unguarded GET path leaks a raw requests error on relay failure;
    # _run must still return a clean dict, not let it escape the tool.
    out = server._run(
        lambda: (_ for _ in ()).throw(requests.exceptions.ConnectionError("x")))
    assert out["ok"] is False


def test_run_wraps_ytdlp_download_error():
    out = server._run(lambda: (_ for _ in ()).throw(DownloadError("blocked")))
    assert out["ok"] is False and "blocked" in out["error"]


def test_smart_download_routes_video_to_ytdlp(monkeypatch):
    monkeypatch.setattr(server, "_ytdlp_download",
                        lambda *a: {"downloaded": True, "url": a[0]})
    out = server.smart_download("https://www.tiktok.com/@x/video/1")
    assert out["ok"] and out["result"]["routed_to"] == "ytdlp"


def test_smart_download_backend_jd_is_strict(monkeypatch):
    # explicit backend='jd' uses download() and does NOT fall back
    class FakeClient:
        def download(self, urls, dest):
            return {"started": True, "urls": urls}
    monkeypatch.setattr(server, "_get_client", lambda: FakeClient())
    out = server.smart_download("https://mega.nz/file/abc", backend="jd")
    assert out["ok"] and out["result"]["routed_to"] == "jd"


def test_smart_download_auto_jd_success_no_fallback(monkeypatch):
    class C:
        def add_and_track(self, url, dest, wait):
            return {"outcome": "downloading", "marker": "m"}
        def remove_tracked(self, m):
            raise AssertionError("should not clean up a working JD download")
    monkeypatch.setattr(server, "_get_client", lambda: C())
    out = server.smart_download("https://mega.nz/file/abc")
    assert out["result"]["routed_to"] == "jd"


def test_smart_download_falls_back_to_ytdlp_on_jd_failure(monkeypatch):
    removed = {}

    class C:
        def add_and_track(self, url, dest, wait):
            return {"outcome": "failed", "reason": "blocked", "marker": "m"}
        def remove_tracked(self, m):
            removed["m"] = m
    monkeypatch.setattr(server, "_get_client", lambda: C())
    monkeypatch.setattr(server, "_ytdlp_download",
                        lambda *a: {"downloaded": True})
    out = server.smart_download("https://example.com/file.bin")
    assert out["result"]["routed_to"] == "jd->ytdlp"
    assert out["result"]["jd_outcome"] == "failed"
    assert removed["m"] == "m"          # cleaned up the failed JD entry first


def test_smart_download_backend_override(monkeypatch):
    monkeypatch.setattr(server, "_ytdlp_download",
                        lambda *a: {"downloaded": True})
    out = server.smart_download("https://mega.nz/file/abc", backend="ytdlp")
    assert out["result"]["routed_to"] == "ytdlp"   # override beats host routing


def test_ytdlp_download_tool_wraps_error(monkeypatch):
    def boom(*a):
        raise DownloadError("nope")
    monkeypatch.setattr(server, "_ytdlp_download", boom)
    assert server.ytdlp_download("https://x")["ok"] is False


def test_tool_returns_error_dict_when_client_fails(monkeypatch):
    class Boom:
        def status(self):
            raise MYJDException("no connection")
    monkeypatch.setattr(server, "_get_client", lambda: Boom())
    assert server.status() == {"ok": False, "error": "no connection"}


def test_tool_returns_result_on_success(monkeypatch):
    class Ok:
        def status(self):
            return {"state": "RUNNING", "speed_bps": 0}
    monkeypatch.setattr(server, "_get_client", lambda: Ok())
    assert server.status() == {
        "ok": True, "result": {"state": "RUNNING", "speed_bps": 0}}


@pytest.mark.parametrize("call", [
    lambda: server.status(),
    lambda: server.list_accounts(),
    lambda: server.list_premium_hosters(),
    lambda: server.get_storage_info(),
    lambda: server.get_speed_limit(),
    lambda: server.set_speed_limit(True, 1),
    lambda: server.list_captchas(),
    lambda: server.find("x"),
    lambda: server.check_availability(["u"]),
    lambda: server.download(["u"]),
    lambda: server.reconnect(),
    lambda: server.restart_jd(),
    lambda: server.remove_accounts(["1"]),
    lambda: server.set_account_enabled(False, ["1"]),
])
def test_new_tools_wrap_errors_in_dict(monkeypatch, call):
    """Every new tool must return a clean error dict, never raise, on failure."""
    class Boom:
        def __getattr__(self, name):
            def raiser(*a, **k):
                raise MYJDException("boom")
            return raiser
    monkeypatch.setattr(server, "_get_client", lambda: Boom())
    assert call() == {"ok": False, "error": "boom"}
