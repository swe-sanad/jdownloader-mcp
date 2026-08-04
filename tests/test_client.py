"""Unit tests for the JDClient → myjdapi mapping, using a fake device.

No live JDownloader, no network. Each test asserts the real observable: which
namespace method got which args, and the shape the client returns.
"""
from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest
import requests

from jdownloader_mcp.client import JDClient, JDError, _ids, _pct, load_env
from myjdapi import (
    MYJDConnectionException,
    MYJDDeviceNotFoundException,
    MYJDException,
    MYJDInternalServerErrorException,
)


def make_client(device=None):
    """JDClient wired to a fake connector. Returns (client, jd, device)."""
    device = device or MagicMock(name="device")
    jd = MagicMock(name="jd")
    jd.get_device.return_value = device
    connector = MagicMock(name="connector", return_value=jd)
    client = JDClient("me@example.com", "pw", "JD-Home", connector=connector)
    return client, jd, device


# --- helpers -----------------------------------------------------------------
def test_ids_normalizes():
    assert _ids(None) == []
    assert _ids("123") == ["123"]          # a bare id string, not split into chars
    assert _ids(["1", 2]) == ["1", "2"]
    assert _ids((1, 2)) == ["1", "2"]


def test_pct():
    assert _pct(50, 100) == 50.0
    assert _pct(0, 0) == 0.0               # no divide-by-zero
    assert _pct(None, None) == 0.0
    assert _pct(1, 3) == 33.3
    assert _pct(5, -1) == 0.0              # JD unknown-size sentinel, never negative


# --- connection --------------------------------------------------------------
def test_connect_flow_passes_device_name():
    client, jd, device = make_client()
    assert client.connect() is device
    jd.set_app_key.assert_called_once()
    jd.connect.assert_called_once_with("me@example.com", "pw")
    jd.update_devices.assert_called_once()
    jd.get_device.assert_called_once_with(device_name="JD-Home")


def test_connect_bumps_relay_timeout():
    # myjdapi's 3s default is too aggressive; we widen it on connect.
    client, jd, device = make_client()
    client._timeout = 20
    client.connect()
    assert jd._Myjdapi__timeout == 20


def test_device_property_connects_lazily():
    client, jd, device = make_client()
    assert client._device is None
    assert client.device is device
    jd.connect.assert_called_once()


def test_device_not_found_becomes_jderror():
    jd = MagicMock()
    jd.get_device.side_effect = MYJDDeviceNotFoundException("nope")
    jd.list_devices.return_value = [{"name": "Other"}]
    client = JDClient("e", "p", "Missing", connector=MagicMock(return_value=jd))
    with pytest.raises(JDError) as ei:
        client.connect()
    assert "Missing" in str(ei.value) and "Other" in str(ei.value)


def test_reconnect_once_on_dropped_connection():
    client, jd, device = make_client()
    device.linkgrabber.is_collecting.side_effect = [
        MYJDConnectionException("dropped"), True,
    ]
    # is_collecting is called inside list_linkgrabber; also stub the queries.
    device.linkgrabber.query_packages.return_value = []
    device.linkgrabber.query_links.return_value = []
    out = client.list_linkgrabber()
    assert out["collecting"] is True
    assert jd.connect.call_count == 2      # reconnected exactly once


def test_reconnect_is_bounded_second_drop_propagates():
    # Locks the retry to exactly once: a 2nd consecutive drop must propagate,
    # not loop forever. Guards against an unbounded-retry regression.
    client, jd, device = make_client()
    device.linkgrabber.query_packages.return_value = []
    device.linkgrabber.query_links.return_value = []
    device.linkgrabber.is_collecting.side_effect = [
        MYJDConnectionException("dropped"),
        MYJDConnectionException("still dropped"),
    ]
    with pytest.raises(MYJDConnectionException):
        client.list_linkgrabber()
    assert jd.connect.call_count == 2      # one reconnect, then give up


def test_bad_credentials_becomes_jderror():
    client, jd, device = make_client()
    jd.connect.side_effect = MYJDException("bad login")
    with pytest.raises(JDError) as ei:
        client.connect()
    assert "Could not connect" in str(ei.value) and "MYJD_EMAIL" in str(ei.value)


def test_network_error_during_connect_becomes_jderror():
    # myjdapi's GET path is unguarded, so a relay/network failure raises a raw
    # requests error — it must still become a clean JDError, not leak.
    client, jd, device = make_client()
    jd.connect.side_effect = requests.exceptions.ConnectionError("no route")
    with pytest.raises(JDError) as ei:
        client.connect()
    assert "Could not connect" in str(ei.value)


def test_direct_mode_uses_direct_connect():
    device = MagicMock(name="device")
    jd = MagicMock(name="jd")
    jd.direct_connect.return_value = True
    jd.get_device.return_value = device
    client = JDClient(mode="direct", direct_ip="127.0.0.1", direct_port=3128,
                      connector=MagicMock(return_value=jd))
    assert client.connect() is device
    jd.direct_connect.assert_called_once_with("127.0.0.1", 3128)
    jd.connect.assert_not_called()          # no cloud handshake in direct mode


def test_direct_mode_failure_raises_jderror():
    jd = MagicMock()
    jd.direct_connect.return_value = False   # RemoteAPI ping failed
    client = JDClient(mode="direct", connector=MagicMock(return_value=jd))
    with pytest.raises(JDError):
        client.connect()


# --- add ---------------------------------------------------------------------
def test_add_links_builds_params_dict():
    client, jd, device = make_client()
    client.add_links(
        ["http://a/1", "http://a/2"],
        package="Pkg", destination_folder="D:/dl",
        priority="HIGH", autostart=True, extract_password="x",
    )
    (params,), _ = device.linkgrabber.add_links.call_args
    d = params[0]
    assert d["links"] == "http://a/1\nhttp://a/2"     # newline-joined
    assert d["packageName"] == "Pkg"
    assert d["destinationFolder"] == "D:/dl"
    assert d["priority"] == "HIGH"
    assert d["autostart"] is True
    assert d["extractPassword"] == "x"
    assert d["overwritePackagizerRules"] is False


def test_add_container():
    client, jd, device = make_client()
    client.add_container("DLC", "<data>")
    device.linkgrabber.add_container.assert_called_once_with("DLC", "<data>")


# --- inspect -----------------------------------------------------------------
def test_list_downloads_adds_progress_pct():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 1, "bytesLoaded": 25, "bytesTotal": 100},
        {"uuid": 2, "bytesLoaded": 0, "bytesTotal": 0},
    ]
    out = client.list_downloads()
    assert out["packages"][0]["progress_pct"] == 25.0
    assert out["packages"][1]["progress_pct"] == 0.0


def test_list_linkgrabber_shape():
    client, jd, device = make_client()
    device.linkgrabber.query_packages.return_value = [{"uuid": 1}]
    device.linkgrabber.query_links.return_value = [{"uuid": 2}]
    device.linkgrabber.is_collecting.return_value = False
    out = client.list_linkgrabber()
    assert out == {"collecting": False,
                   "packages": [{"uuid": 1}], "links": [{"uuid": 2}]}


def test_status():
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {
        "state": "RUNNING", "running": True, "pause": False, "speed": 4096,
        "premium": True, "limit": False, "limitspeed": 0,
        "download_current": 100, "download_complete": 500,
    }
    device.update.is_update_available.return_value = True
    out = client.status()
    assert out["state"] == "RUNNING"
    assert out["speed_bps"] == 4096
    assert out["premium"] is True
    assert out["speed_limited"] is False
    assert out["update_available"] is True


# --- wait_for ----------------------------------------------------------------
def test_wait_for_finished_immediately():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 7, "finished": True, "bytesLoaded": 10, "bytesTotal": 10},
    ]
    out = client.wait_for("7", timeout_s=10)
    assert out["state"] == "finished"


def test_wait_for_not_found():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = []
    assert client.wait_for("99")["state"] == "not_found"


def test_wait_for_timeout_returns_still_running():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 7, "finished": False, "status": "Downloading",
         "running": True, "bytesLoaded": 5},
    ]
    # zero timeout -> deadline already passed on first check, no sleep needed
    out = client.wait_for("7", timeout_s=0)
    assert out["state"] == "still_running"


def test_wait_for_stalled_when_idle_no_progress():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 7, "finished": False, "status": "Waiting 60:00 min",
         "running": False, "bytesLoaded": 0},
    ]
    assert client.wait_for("7", timeout_s=0)["state"] == "stalled"


def test_wait_for_repolls_until_finished(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    device.downloads.query_packages.side_effect = [
        [{"uuid": 7, "finished": False, "status": "Downloading",
          "running": True, "bytesLoaded": 3}],
        [{"uuid": 7, "finished": True, "bytesLoaded": 10, "bytesTotal": 10}],
    ]
    out = client.wait_for("7", timeout_s=60)
    assert out["state"] == "finished"
    assert device.downloads.query_packages.call_count == 2  # actually re-polled


def test_wait_for_failed():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 7, "finished": False, "status": "Download Error"},
    ]
    assert client.wait_for("7", timeout_s=5)["state"] == "failed"


# --- transition & run --------------------------------------------------------
def test_move_to_downloads_arg_order():
    client, jd, device = make_client()
    client.move_to_downloads(package_ids=["p1"], link_ids="l1")
    device.linkgrabber.move_to_downloadlist.assert_called_once_with(
        ["l1"], ["p1"])       # (link_ids, package_ids)


@pytest.mark.parametrize("action,method", [
    ("start", "start_downloads"),
    ("resume", "start_downloads"),
    ("stop", "stop_downloads"),
])
def test_control_downloads_maps(action, method):
    client, jd, device = make_client()
    client.control_downloads(action)
    getattr(device.downloadcontroller, method).assert_called_once_with()


def test_control_downloads_pause_passes_true():
    client, jd, device = make_client()
    client.control_downloads("pause")
    device.downloadcontroller.pause_downloads.assert_called_once_with(True)


def test_control_downloads_unknown_raises():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.control_downloads("frobnicate")


def test_force_start_arg_order():
    client, jd, device = make_client()
    client.force_start(package_ids=["p1"], link_ids=["l1"])
    device.downloadcontroller.force_download.assert_called_once_with(
        ["l1"], ["p1"])


def test_set_priority_linkgrabber():
    client, jd, device = make_client()
    client.set_priority("HIGH", stage="linkgrabber", package_ids=["p1"])
    device.linkgrabber.set_priority.assert_called_once_with("HIGH", [], ["p1"])


def test_set_priority_downloads_uses_raw_action():
    client, jd, device = make_client()
    client.set_priority("HIGH", stage="downloads", package_ids=["p1"])
    device.action.assert_called_once_with(
        "/downloadsV2/setPriority", ["HIGH", [], ["p1"]], "POST")


def test_set_priority_invalid_raises():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.set_priority("URGENT")


def test_set_enabled_stage_routing():
    client, jd, device = make_client()
    client.set_enabled(False, stage="downloads", link_ids=["l1"])
    device.downloads.set_enabled.assert_called_once_with(False, ["l1"], [])


def test_set_enabled_linkgrabber_routing():
    client, jd, device = make_client()
    client.set_enabled(True, stage="linkgrabber", link_ids=["l1"])
    device.linkgrabber.set_enabled.assert_called_once_with(True, ["l1"], [])


def test_remove_linkgrabber_routing():
    client, jd, device = make_client()
    client.remove(stage="linkgrabber", package_ids=["p1"])
    device.linkgrabber.remove_links.assert_called_once_with([], ["p1"])


def test_set_enabled_invalid_stage_raises():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.set_enabled(True, stage="bogus")


def test_remove_invalid_stage_raises():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.remove(stage="bogus", package_ids=["p1"])


# --- directories -------------------------------------------------------------
def test_get_directories_returns_save_paths():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 1, "name": "Pkg", "saveTo": "D:/dl/Pkg"},
    ]
    device.config.get.return_value = "D:/dl"
    device.extensions.list.return_value = []
    out = client.get_directories(package_ids=["1"])
    assert out["packages"] == [
        {"uuid": 1, "name": "Pkg", "save_to": "D:/dl/Pkg"}]
    assert out["default_download_folder"] == "D:/dl"
    # pin the actual config path queried, not just the (arg-independent) value
    device.config.get.assert_any_call(
        "org.jdownloader.settings.GeneralSettings", None, "DefaultDownloadFolder")


def test_config_get_swallows_keyerror():
    # myjdapi's action() raises a raw KeyError on an error-shaped config response
    # (bad key / interface unavailable). _config_get must return None, not crash.
    client, jd, device = make_client()
    device.config.get.side_effect = KeyError("data")
    assert client._config_get("iface", "key") is None


def test_extraction_info_skips_config_probe_when_extension_absent():
    client, jd, device = make_client()
    device.extensions.list.return_value = []          # no extraction extension
    info = client._extraction_info()
    assert info == {"extension_id": None, "installed": False, "enabled": False}
    device.config.get.assert_not_called()             # no ExtractionConfig probe


def test_get_directories_survives_config_keyerror():
    # The live failure: get_directories must not crash when a config read errors.
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"uuid": 1, "name": "Pkg", "saveTo": "D:/dl/Pkg"}]
    device.config.get.side_effect = KeyError("data")
    device.extensions.list.return_value = []
    out = client.get_directories(package_ids=["1"])
    assert out["packages"][0]["save_to"] == "D:/dl/Pkg"
    assert out["default_download_folder"] is None      # swallowed, not raised


def test_set_download_dir():
    client, jd, device = make_client()
    client.set_download_dir("D:/new", ["p1", "p2"])
    device.downloads.set_dl_location.assert_called_once_with(
        "D:/new", ["p1", "p2"])


def test_set_extraction_toggles_and_sets_path():
    client, jd, device = make_client()
    device.extensions.list.return_value = [
        {"id": "org...extraction.ExtractionExtension", "name": "Extraction"}]
    client.set_extraction(enabled=True, custom_path="D:/extract")
    device.extensions.setEnabled.assert_called_once_with(
        "org...extraction.ExtractionExtension", True)
    cfg = "org.jdownloader.extensions.extraction.ExtractionConfig"
    device.config.set.assert_any_call(cfg, None, "CustomExtractionPath",
                                      "D:/extract")
    device.config.set.assert_any_call(cfg, None, "CustomExtractionPathEnabled",
                                      True)


# --- finish ------------------------------------------------------------------
def test_remove_from_list_only():
    client, jd, device = make_client()
    client.remove(stage="downloads", package_ids=["p1"])
    device.downloads.remove_links.assert_called_once_with([], ["p1"])


def test_remove_from_disk_uses_cleanup():
    client, jd, device = make_client()
    client.remove(stage="downloads", package_ids=["p1"], from_disk=True)
    device.downloads.cleanup.assert_called_once_with(
        "DELETE_ALL", "REMOVE_LINKS_AND_DELETE_FILES", "SELECTED", [], ["p1"])


def test_reset():
    client, jd, device = make_client()
    client.reset(link_ids=["l1"])
    device.downloads.reset_links.assert_called_once_with(["l1"], [])


# --- escape hatch ------------------------------------------------------------
def test_raw_action_passthrough():
    client, jd, device = make_client()
    client.raw_action("/some/path", ["a", "b"])
    device.action.assert_called_once_with("/some/path", ["a", "b"], "POST")


def test_raw_action_default_params():
    client, jd, device = make_client()
    client.raw_action("/ping")
    device.action.assert_called_once_with("/ping", [], "POST")


# --- v0.2: composite / ergonomic ---------------------------------------------
def test_download_returns_queue_package(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    # first query = pre-add snapshot (empty), second = the new package appears.
    device.downloads.query_packages.side_effect = [
        [],
        [{"name": "mine", "uuid": 5, "bytesLoaded": 0, "bytesTotal": 10}],
    ]
    out = client.download(
        ["http://x/1"], dest="D:/dl", package="mine", priority="HIGH")
    assert out["started"] is True and out["package"]["uuid"] == 5
    (params,), _ = device.linkgrabber.add_links.call_args
    assert params[0]["autostart"] is True
    assert params[0]["overwritePackagizerRules"] is True
    assert params[0]["packageName"] == "mine"
    assert params[0]["destinationFolder"] == "D:/dl"   # dest passthrough
    assert params[0]["priority"] == "HIGH"             # priority passthrough


def test_download_timeout_path_reports_not_started(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    # deadline already elapsed on first check; never in the downloads queue,
    # but still resolving in the linkgrabber.
    monkeypatch.setattr("jdownloader_mcp.client.time.monotonic",
                        lambda: 10 ** 9)
    device.downloads.query_packages.return_value = []
    device.linkgrabber.query_packages.return_value = [{"name": "mine", "uuid": 1}]
    device.linkgrabber.query_links.return_value = []
    out = client.download(["http://x/1"], package="mine", timeout_s=0)
    assert out == {"started": False, "package_name": "mine", "state": "resolving"}


def _fix_uuid(monkeypatch, hexval):
    monkeypatch.setattr("jdownloader_mcp.client.uuid.uuid4",
                        lambda: type("U", (), {"hex": hexval})())


def test_add_and_track_downloading(monkeypatch):
    client, jd, device = make_client()
    _fix_uuid(monkeypatch, "abcd1234")
    marker = "jdmcp-fb-abcd1234"
    device.downloads.query_packages.return_value = [{"name": marker, "uuid": 5}]
    device.downloads.query_links.return_value = [{"running": True, "finished": False}]
    out = client.add_and_track("http://x", timeout_s=10)
    assert out["outcome"] == "downloading" and out["marker"] == marker


def test_add_and_track_finished(monkeypatch):
    client, jd, device = make_client()
    _fix_uuid(monkeypatch, "abcd1235")
    marker = "jdmcp-fb-abcd1235"
    device.downloads.query_packages.return_value = [{"name": marker, "uuid": 5}]
    device.downloads.query_links.return_value = [{"finished": True}]
    assert client.add_and_track("http://x")["outcome"] == "finished"


def test_add_and_track_failed_blocked(monkeypatch):
    client, jd, device = make_client()
    _fix_uuid(monkeypatch, "abcd1236")
    marker = "jdmcp-fb-abcd1236"
    device.downloads.query_packages.return_value = [{"name": marker, "uuid": 5}]
    device.downloads.query_links.return_value = [
        {"finished": False, "enabled": True, "speed": 0, "bytesLoaded": 0,
         "status": "Try restarting this link (plugin outdated?)"}]
    out = client.add_and_track("http://x")
    assert out["outcome"] == "failed" and "plugin" in out["reason"]


def test_add_and_track_failed_offline_in_linkgrabber(monkeypatch):
    client, jd, device = make_client()
    _fix_uuid(monkeypatch, "abcd1237")
    marker = "jdmcp-fb-abcd1237"
    device.downloads.query_packages.return_value = []              # not queued
    device.linkgrabber.query_packages.return_value = [
        {"name": marker, "uuid": 9, "childCount": 1, "availableOnlineCount": 0}]
    device.linkgrabber.is_collecting.return_value = False
    out = client.add_and_track("http://x")
    assert out["outcome"] == "failed" and "offline" in out["reason"]


def test_add_and_track_times_out(monkeypatch):
    client, jd, device = make_client()
    _fix_uuid(monkeypatch, "abcd1238")
    device.downloads.query_packages.return_value = []
    device.linkgrabber.query_packages.return_value = []
    device.linkgrabber.is_collecting.return_value = True
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    clk = iter([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    monkeypatch.setattr("jdownloader_mcp.client.time.monotonic", lambda: next(clk))
    assert client.add_and_track("http://x", timeout_s=5)["outcome"] == "failed"


def test_remove_tracked():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [{"name": "jdmcp-fb-z", "uuid": 1}]
    device.linkgrabber.query_packages.return_value = [{"name": "jdmcp-fb-z", "uuid": 2}]
    out = client.remove_tracked("jdmcp-fb-z")
    device.downloads.remove_links.assert_called_once_with([], [1])
    device.linkgrabber.remove_links.assert_called_once_with([], [2])
    assert out["downloads"] == 1 and out["linkgrabber"] == 1


def test_check_availability_reports_and_cleans_up(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr("jdownloader_mcp.client.uuid.uuid4",
                        lambda: type("U", (), {"hex": "abcd1234ef"})())
    marker = "jdmcp-check-abcd1234"
    device.linkgrabber.query_packages.return_value = [
        {"name": marker, "uuid": 9, "childCount": 1}]
    device.linkgrabber.is_collecting.return_value = False   # crawl settled
    device.linkgrabber.query_links.return_value = [
        {"url": "u", "name": "f", "availability": "ONLINE",
         "bytesTotal": 100, "host": "h"}]
    out = client.check_availability(["u"])
    assert out["timed_out"] is False
    assert out["links"][0]["availability"] == "ONLINE"
    device.linkgrabber.remove_links.assert_called_once_with([], [9])  # cleanup


def test_check_availability_waits_for_crawl_to_settle(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    monkeypatch.setattr("jdownloader_mcp.client.uuid.uuid4",
                        lambda: type("U", (), {"hex": "aaaa1111bb"})())
    marker = "jdmcp-check-aaaa1111"
    device.linkgrabber.query_packages.return_value = [{"name": marker, "uuid": 3}]
    # still collecting on the first poll, settled on the second — only then read
    device.linkgrabber.is_collecting.side_effect = [True, False]
    device.linkgrabber.query_links.return_value = [
        {"url": "u", "availability": "ONLINE", "bytesTotal": 9}]
    out = client.check_availability(["u"], timeout_s=30)
    assert out["timed_out"] is False
    assert out["links"][0]["availability"] == "ONLINE"
    assert device.linkgrabber.is_collecting.call_count == 2  # actually waited


def test_check_availability_timeout_still_cleans_up(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    monkeypatch.setattr("jdownloader_mcp.client.time.monotonic", lambda: 10 ** 9)
    monkeypatch.setattr("jdownloader_mcp.client.uuid.uuid4",
                        lambda: type("U", (), {"hex": "bbbb2222cc"})())
    marker = "jdmcp-check-bbbb2222"
    device.linkgrabber.query_packages.return_value = [{"name": marker, "uuid": 7}]
    device.linkgrabber.is_collecting.return_value = True    # never settles
    device.linkgrabber.query_links.return_value = [
        {"url": "u", "availability": "UNKNOWN"}]
    # timeout_s=0 -> with the frozen clock the deadline is already reached, so
    # the loop exits via the deadline branch on the first pass (no spin).
    out = client.check_availability(["u"], timeout_s=0)
    assert out["timed_out"] is True
    device.linkgrabber.remove_links.assert_called_once_with([], [7])  # cleanup


def test_find_searches_both_lists():
    client, jd, device = make_client()
    device.linkgrabber.query_packages.return_value = [{"name": "Foo LG", "uuid": 1}]
    device.linkgrabber.query_links.return_value = []
    device.downloads.query_packages.return_value = [{"name": "Foo DL", "uuid": 2}]
    stages = {(m["uuid"], m["stage"]) for m in client.find("foo")["matches"]}
    assert (1, "linkgrabber") in stages and (2, "downloads") in stages


# --- v0.2: accounts ----------------------------------------------------------
def test_list_accounts():
    client, jd, device = make_client()
    device.accounts.list_accounts.return_value = [{"hostname": "x.com", "uuid": 1}]
    assert client.list_accounts() == {"accounts": [{"hostname": "x.com", "uuid": 1}]}


def test_list_premium_hosters_filter():
    client, jd, device = make_client()
    device.accounts.list_premium_hoster.return_value = [
        "a.com", "big.com", "abc.net", "ada.io"]   # 3 contain "a" beyond limit
    out = client.list_premium_hosters(filter="a", limit=2)
    assert out["total"] == 3          # full filtered count, not post-limit
    assert len(out["hosters"]) == 2   # capped by limit


def test_add_account_arg_order():
    client, jd, device = make_client()
    client.add_account("mega.nz", "user", "pw")
    device.accounts.add_account.assert_called_once_with("mega.nz", "user", "pw")


def test_remove_accounts():
    client, jd, device = make_client()
    client.remove_accounts(["1", "2"])
    device.accounts.remove_accounts.assert_called_once_with(["1", "2"])


def test_set_account_enabled_routes():
    client, jd, device = make_client()
    client.set_account_enabled(True, ["1"])
    device.accounts.enable_accounts.assert_called_once_with(["1"])
    client.set_account_enabled(False, ["2"])
    device.accounts.disable_accounts.assert_called_once_with(["2"])


def test_refresh_accounts_all_when_none():
    client, jd, device = make_client()
    device.accounts.list_accounts.return_value = [{"uuid": 1}, {"uuid": 2}]
    client.refresh_accounts()
    device.accounts.refresh_accounts.assert_called_once_with(["1", "2"])


# --- v0.2: system / speed / captcha ------------------------------------------
def test_get_storage_info_computes_gb_and_pct():
    client, jd, device = make_client()
    device.system.get_storage_info.return_value = [
        {"path": "C:\\", "free": 50 * 1024 ** 3, "size": 100 * 1024 ** 3}]
    d = client.get_storage_info()["drives"][0]
    assert d["free_gb"] == 50.0 and d["used_pct"] == 50.0


def test_get_storage_info_full_disk():
    # free == 0 (disk full) must report 0.0, not None — the state this exists for.
    client, jd, device = make_client()
    device.system.get_storage_info.return_value = [
        {"path": "C:\\", "free": 0, "size": 100 * 1024 ** 3}]
    d = client.get_storage_info()["drives"][0]
    assert d["free_gb"] == 0.0 and d["used_pct"] == 100.0


def test_restart_jd():
    client, jd, device = make_client()
    client.restart_jd()
    device.system.restart_jd.assert_called_once_with()


def test_get_speed_limit():
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {"limit": True, "limitspeed": 1024}
    assert client.get_speed_limit() == {"enabled": True, "limit_bps": 1024}


def test_set_speed_limit_enable_and_value():
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {"limit": True, "limitspeed": 2048}
    out = client.set_speed_limit(True, 2048)
    device.toolbar.enable_downloadSpeedLimit.assert_called_once_with()
    device.config.set.assert_called_once_with(
        "org.jdownloader.settings.GeneralSettings", None,
        "DownloadSpeedLimit", 2048)
    assert out["limit_bps"] == 2048


def test_set_speed_limit_disable_skips_config():
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {"limit": False, "limitspeed": 0}
    client.set_speed_limit(False)
    device.toolbar.disable_downloadSpeedLimit.assert_called_once_with()
    device.config.set.assert_not_called()


def test_list_captchas():
    client, jd, device = make_client()
    device.captcha.list.return_value = [{"id": 1}]
    assert client.list_captchas() == {"captchas": [{"id": 1}]}


def test_get_and_answer_captcha():
    client, jd, device = make_client()
    client.get_captcha("42")
    device.captcha.get.assert_called_once_with("42")
    client.answer_captcha("42", "hello")
    device.captcha.solve.assert_called_once_with("42", "hello")


def test_reconnect():
    client, jd, device = make_client()
    client.reconnect()
    device.reconnect.do_reconnect.assert_called_once_with()


# --- stdlib .env loader ------------------------------------------------------
def test_load_env_parses_and_respects_existing(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n\nFOO=bar\nQUOTED='q z'\nDQUOTED=\"dq\"\nEXISTING=new\n",
        encoding="utf-8")
    monkeypatch.setenv("EXISTING", "keep")
    for k in ("FOO", "QUOTED", "DQUOTED"):
        monkeypatch.delenv(k, raising=False)
    load_env(str(env))
    assert os.environ["FOO"] == "bar"
    assert os.environ["QUOTED"] == "q z"       # single quotes stripped
    assert os.environ["DQUOTED"] == "dq"       # double quotes stripped
    assert os.environ["EXISTING"] == "keep"    # existing var not overridden


def test_load_env_value_keeps_specials_and_equals(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PW=.!r6ZY=s47FW\n", encoding="utf-8")   # '=' inside value
    monkeypatch.delenv("PW", raising=False)
    load_env(str(env))
    assert os.environ["PW"] == ".!r6ZY=s47FW"   # split on first '=' only


# --- v0.3 tier A: config ----------------------------------------------------
def test_get_config():
    client, jd, device = make_client()
    device.config.get.return_value = "D:/dl"
    out = client.get_config("iface", "key")
    device.config.get.assert_called_once_with("iface", None, "key")
    assert out == {"interface": "iface", "key": "key", "value": "D:/dl"}


def test_get_config_keyerror_becomes_jderror():
    client, jd, device = make_client()
    device.config.get.side_effect = KeyError("data")   # myjdapi error response
    with pytest.raises(JDError):
        client.get_config("iface", "badkey")


def test_list_config_filters_and_limits():
    client, jd, device = make_client()
    device.config.list.return_value = [
        {"interfaceName": "General", "key": "MaxSpeed", "value": 1},
        {"interfaceName": "General", "key": "MinSpeed", "value": 2},
        {"interfaceName": "Other", "key": "Foo", "value": 3},
    ]
    out = client.list_config(filter="speed", limit=1)
    assert out["total"] == 2          # MaxSpeed + MinSpeed match
    assert len(out["entries"]) == 1   # capped by limit
    assert out["entries"][0]["interface"] == "General"


def test_set_config_writes_and_rereads():
    client, jd, device = make_client()
    device.config.get.return_value = 42
    out = client.set_config("iface", "key", 42)
    device.config.set.assert_called_once_with("iface", None, "key", 42)
    assert out["value"] == 42


def test_set_config_keyerror_becomes_jderror():
    client, jd, device = make_client()
    device.config.set.side_effect = KeyError("data")
    with pytest.raises(JDError):
        client.set_config("iface", "bad", 1)


def test_set_config_reports_success_when_write_ok_but_reread_fails():
    # Write succeeds; the confirming re-read fails transiently -> must NOT
    # masquerade as a write failure; return the value we set.
    client, jd, device = make_client()
    device.config.set.return_value = None
    device.config.get.side_effect = KeyError("data")
    out = client.set_config("iface", "key", 7)
    assert out == {"interface": "iface", "key": "key", "value": 7}


# --- v0.3 tier A: cleanup + update ------------------------------------------
def test_clear_linkgrabber_backs_up_then_clears(tmp_path, monkeypatch):
    monkeypatch.setattr("jdownloader_mcp.client.tempfile.gettempdir",
                        lambda: str(tmp_path))
    client, jd, device = make_client()
    device.linkgrabber.query_links.return_value = [
        {"url": "http://a/1"}, {"url": "http://a/2"}]
    out = client.clear_linkgrabber()
    device.linkgrabber.clear_list.assert_called_once_with()
    assert out["backed_up"] == 2 and out["backup_file"]
    with open(out["backup_file"], encoding="utf-8") as f:
        assert f.read().splitlines() == ["http://a/1", "http://a/2"]


def test_clear_linkgrabber_no_backup():
    client, jd, device = make_client()
    out = client.clear_linkgrabber(backup=False)
    device.linkgrabber.query_links.assert_not_called()   # skipped the backup
    device.linkgrabber.clear_list.assert_called_once_with()
    assert out["backed_up"] == 0


def test_restore_linkgrabber_readds(tmp_path):
    client, jd, device = make_client()
    bf = tmp_path / "bk.txt"
    bf.write_text("http://a/1\nhttp://a/2\n", encoding="utf-8")
    out = client.restore_linkgrabber(str(bf))
    assert out["restored"] == 2
    (params,), _ = device.linkgrabber.add_links.call_args
    assert params[0]["links"] == "http://a/1\nhttp://a/2"


def test_restore_linkgrabber_missing_file_raises():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.restore_linkgrabber("/no/such/file.txt")


def test_recommend_prioritizes_fixes():
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {"state": "STOPPED_STATE", "speed": 0}
    device.update.is_update_available.return_value = False
    device.downloads.query_links.return_value = [
        {"finished": False, "enabled": True, "status": "File not found"},   # error
        {"finished": False, "enabled": True, "host": "tiktok.com",
         "status": "Try restarting this link (plugin outdated?)"},          # blocked
    ]
    device.captcha.list.return_value = [{"id": 1}]      # captcha -> priority 1
    device.dialogs.list.return_value = []
    device.system.get_storage_info.return_value = []
    device.accounts.list_accounts.return_value = []
    out = client.recommend()
    actions = [r["action"] for r in out["recommendations"]]
    assert out["recommendations"][0]["priority"] == 1   # captcha/error first
    assert any("clean_downloads" in a for a in actions)  # offline links flagged
    assert any("update_jd" in a for a in actions)        # blocked host flagged


@pytest.mark.parametrize("what,action", [
    ("finished", "DELETE_FINISHED"),
    ("offline", "DELETE_OFFLINE"),
    ("failed", "DELETE_FAILED"),
    ("disabled", "DELETE_DISABLED"),
    ("all", "DELETE_ALL"),
])
def test_clean_downloads_maps_each_category(what, action):
    client, jd, device = make_client()
    assert client.clean_downloads(what) == {"cleaned": what}
    device.downloads.cleanup.assert_called_once_with(
        action, "REMOVE_LINKS_ONLY", "ALL", [], [])


def test_clean_downloads_default_is_finished():
    client, jd, device = make_client()
    client.clean_downloads()
    device.downloads.cleanup.assert_called_once_with(
        "DELETE_FINISHED", "REMOVE_LINKS_ONLY", "ALL", [], [])


def test_clean_downloads_unknown_raises():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.clean_downloads("bogus")


@pytest.mark.parametrize("link,cat", [
    ({"finished": True}, "done"),
    ({"finished": False, "enabled": False}, "stopped"),
    ({"finished": False, "enabled": True, "running": True}, "downloading"),
    ({"finished": False, "enabled": True, "speed": 500}, "downloading"),
    ({"finished": False, "enabled": True, "status": "File not found"}, "error"),
    ({"finished": False, "enabled": True,
      "status": "Try restarting this link (plugin outdated?)"}, "blocked"),
    ({"finished": False, "enabled": True, "status": ""}, "pending"),
])
def test_download_category(link, cat):
    from jdownloader_mcp.client import _download_category
    assert _download_category(link) == cat


def test_monitor_buckets_counts_and_active():
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {"state": "RUNNING", "speed": 700}
    device.update.is_update_available.return_value = False
    device.downloads.query_links.return_value = [
        {"finished": True},                                        # done
        {"finished": False, "enabled": False},                     # stopped
        {"finished": False, "enabled": True, "running": True,
         "name": "x", "host": "h", "bytesLoaded": 5, "bytesTotal": 10,
         "speed": 700, "eta": 3},                                  # downloading
        {"finished": False, "enabled": True, "status": "File not found"},  # error
        {"finished": False, "enabled": True, "host": "tiktok.com",
         "status": "Try restarting this link (plugin outdated?)"},  # blocked
        {"finished": False, "enabled": True, "status": ""},        # pending
    ]
    device.captcha.list.return_value = []
    device.dialogs.list.return_value = []
    out = client.monitor()
    assert out["counts"] == {"downloading": 1, "pending": 1, "done": 1,
                             "stopped": 1, "error": 1, "blocked": 1}
    assert out["active"][0]["progress_pct"] == 50.0
    assert out["active"][0]["speed_bps"] == 700
    assert out["blocked_by_host"] == {"tiktok.com": 1}
    assert out["speed_bps"] == 700
    assert len(out["signature"]) == 12          # change-detection signature


def test_monitor_signature_ignores_progress_but_tracks_status():
    # Same status buckets but different progress% -> SAME signature (quiet).
    # A bucket change -> DIFFERENT signature (emit).
    client, jd, device = make_client()
    device.toolbar.get_status.return_value = {"state": "RUNNING", "speed": 1}
    device.update.is_update_available.return_value = False
    device.captcha.list.return_value = []
    device.dialogs.list.return_value = []
    base = [{"finished": False, "enabled": True, "running": True, "name": "a",
             "host": "h", "bytesLoaded": 1, "bytesTotal": 10, "speed": 1}]
    device.downloads.query_links.return_value = base
    sig1 = client.monitor()["signature"]
    base[0]["bytesLoaded"] = 9                    # progress only
    sig2 = client.monitor()["signature"]
    assert sig1 == sig2                           # progress tick: no change
    device.downloads.query_links.return_value = base + [
        {"finished": False, "enabled": True, "status": "File not found"}]
    assert client.monitor()["signature"] != sig1  # new 'error' bucket: change


def test_wait_for_change_returns_on_change(monkeypatch):
    client, jd, device = make_client()
    # baseline "aaa"; monitor now reports "bbb" -> changed immediately
    monkeypatch.setattr(client, "monitor",
                        lambda: {"signature": "bbb", "state": "RUNNING"})
    out = client.wait_for_change(since="aaa", timeout_s=10, poll_s=5)
    assert out["changed"] is True
    assert out["snapshot"]["signature"] == "bbb"


def test_wait_for_change_times_out_when_stable(monkeypatch):
    client, jd, device = make_client()
    monkeypatch.setattr(client, "monitor", lambda: {"signature": "same"})
    monkeypatch.setattr("jdownloader_mcp.client.time.monotonic", lambda: 10 ** 9)
    monkeypatch.setattr("jdownloader_mcp.client.time.sleep", lambda *_: None)
    out = client.wait_for_change(since="same", timeout_s=0, poll_s=5)
    assert out["changed"] is False and out["timed_out"] is True


def test_diagnose_queue_aggregates():
    client, jd, device = make_client()
    device.downloads.query_packages.return_value = [
        {"finished": True}, {"finished": False}, {"finished": False}]
    device.downloads.query_links.return_value = [
        {"finished": True, "status": "Finished", "host": "a.com"},
        {"finished": False, "status": "File not found", "host": "a.com"},
        {"finished": False, "status": "File not found", "host": "b.com"},
        {"finished": False, "status": "", "host": "b.com"},
    ]
    device.captcha.list.return_value = [{"id": 1}]
    device.dialogs.list.return_value = []
    out = client.diagnose_queue()
    assert out["packages_total"] == 3
    assert out["packages_unfinished"] == 2
    assert out["links_total"] == 4
    assert out["links_unfinished"] == 3
    assert out["by_status"]["File not found"] == 2   # only unfinished counted
    assert out["by_host"]["b.com"] == 2
    assert out["captchas_pending"] == 1
    assert out["dialogs_pending"] == 0


def test_update_jd():
    client, jd, device = make_client()
    client.update_jd()
    device.update.restart_and_update.assert_called_once_with()


# --- v0.3 tier B: variants / organize ---------------------------------------
def test_get_variants():
    client, jd, device = make_client()
    device.linkgrabber.get_variants.return_value = [{"id": "A", "name": "x"}]
    out = client.get_variants("7")
    device.linkgrabber.get_variants.assert_called_once_with(["7"])
    assert out["variants"][0]["id"] == "A"


def test_get_variants_handles_no_variant_500():
    # JD 500s on non-variant links -> return empty, not an error (verified live).
    client, jd, device = make_client()
    device.linkgrabber.get_variants.side_effect = \
        MYJDInternalServerErrorException("500")
    out = client.get_variants("7")
    assert out["variants"] == [] and "note" in out


def test_set_variant_uses_raw_action():
    client, jd, device = make_client()
    client.set_variant("7", "AAC_256")
    device.action.assert_called_once_with(
        "/linkgrabberv2/setVariant", ["7", "AAC_256"], "POST")


def test_rename_package_and_link():
    client, jd, device = make_client()
    client.rename("New", package_id="9")
    device.linkgrabber.rename_package.assert_called_once_with("9", "New")
    client.rename("New2", link_id="3")
    device.linkgrabber.rename_link.assert_called_once_with("3", "New2")


def test_rename_requires_target():
    client, jd, device = make_client()
    with pytest.raises(JDError):
        client.rename("New")


def test_move_to_new_package_arg_order():
    client, jd, device = make_client()
    client.move_to_new_package("Pkg", package_ids=["p1"], link_ids=["l1"],
                               dest="D:/x", stage="downloads")
    device.downloads.move_to_new_package.assert_called_once_with(
        ["l1"], ["p1"], "Pkg", "D:/x")


def test_get_download_urls_reads_url_from_query_links():
    client, jd, device = make_client()
    device.linkgrabber.query_links.return_value = [
        {"uuid": 1, "name": "a", "url": "http://a/1"},
        {"uuid": 2, "name": "b", "url": "http://b/2"},
    ]
    out = client.get_download_urls(package_ids=["p1"])
    (params,), _ = device.linkgrabber.query_links.call_args
    assert params[0]["packageUUIDs"] == ["p1"] and params[0]["url"] is True
    assert {u["url"] for u in out["urls"]} == {"http://a/1", "http://b/2"}


def test_get_download_urls_filters_by_link_id():
    client, jd, device = make_client()
    device.linkgrabber.query_links.return_value = [
        {"uuid": 1, "url": "http://a/1"}, {"uuid": 2, "url": "http://b/2"}]
    out = client.get_download_urls(link_ids=["2"])
    assert [u["url"] for u in out["urls"]] == ["http://b/2"]  # only uuid 2


# --- v0.3 tier B: extensions / dialogs --------------------------------------
def test_list_extensions():
    client, jd, device = make_client()
    device.extensions.list.return_value = [{"id": "e", "enabled": True}]
    assert client.list_extensions() == {
        "extensions": [{"id": "e", "enabled": True}]}


def test_set_extension_enabled():
    client, jd, device = make_client()
    out = client.set_extension_enabled("ext1", False)
    device.extensions.setEnabled.assert_called_once_with("ext1", False)
    assert out == {"extension_id": "ext1", "enabled": False}


def test_list_dialogs():
    client, jd, device = make_client()
    device.dialogs.list.return_value = [1, 2]
    assert client.list_dialogs() == {"dialogs": [1, 2]}


def test_get_and_answer_dialog():
    client, jd, device = make_client()
    client.get_dialog("5")
    device.dialogs.get.assert_called_once_with("5")
    client.answer_dialog("5", {"ok": True})
    device.dialogs.answer.assert_called_once_with("5", {"ok": True})


# --- v0.3 tier C: basic-auth / account creds --------------------------------
def test_list_basic_auth():
    client, jd, device = make_client()
    device.accounts.list_basic_auth.return_value = [{"id": 1}]
    assert client.list_basic_auth() == {"basic_auth": [{"id": 1}]}


def test_add_basic_auth_arg_order():
    client, jd, device = make_client()
    client.add_basic_auth("FTP", "*ftp.example.com*", "user", "pw")
    device.accounts.add_basic_auth.assert_called_once_with(
        "FTP", "*ftp.example.com*", "user", "pw")


def test_remove_basic_auth():
    client, jd, device = make_client()
    client.remove_basic_auth(["1", "2"])
    device.accounts.remove_basic_auths.assert_called_once_with(["1", "2"])


def test_set_account_credentials():
    client, jd, device = make_client()
    client.set_account_credentials("99", "u", "p")
    device.accounts.set_user_name_and_password.assert_called_once_with(
        "99", "u", "p")


def test_get_premium_hoster_url():
    client, jd, device = make_client()
    device.accounts.get_premium_hoster_url.return_value = "https://x"
    out = client.get_premium_hoster_url("mega.nz")
    device.accounts.get_premium_hoster_url.assert_called_once_with("mega.nz")
    assert out == {"hoster": "mega.nz", "url": "https://x"}
