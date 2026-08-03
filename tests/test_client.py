"""Unit tests for the JDClient → myjdapi mapping, using a fake device.

No live JDownloader, no network. Each test asserts the real observable: which
namespace method got which args, and the shape the client returns.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import requests

from jdownloader_mcp.client import JDClient, JDError, _ids, _pct
from myjdapi import (
    MYJDConnectionException,
    MYJDDeviceNotFoundException,
    MYJDException,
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
    device.downloadcontroller.get_current_state.return_value = "RUNNING"
    device.downloadcontroller.get_speed_in_bytes.return_value = 4096
    assert client.status() == {"state": "RUNNING", "speed_bps": 4096}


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
