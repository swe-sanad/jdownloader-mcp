"""Testable core: a thin wrapper over myjdapi that manages the My.JDownloader
connection/device and exposes the download lifecycle as plain JSON-able dicts.

Kept separate from the MCP glue (server.py) on purpose: inject a fake device via
the `connector` seam to unit-test the API mapping without a live JDownloader.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import uuid
from collections import Counter
from typing import Any

import myjdapi
import requests
from myjdapi import (
    MYJDConnectionException,
    MYJDDeviceNotFoundException,
    MYJDException,
    MYJDInternalServerErrorException,
)

APP_KEY = "jdownloader-mcp"

# JD download-link priorities, most→least urgent (JD core also accepts these).
PRIORITIES = ("HIGHEST", "HIGHER", "HIGH", "DEFAULT", "LOWER", "LOWEST")


class JDError(Exception):
    """User-facing error surfaced by a tool (clean message, no traceback)."""


def _ids(x: Any) -> list[str]:
    """Normalize None | id | list-of-ids into list[str] of JD UUIDs."""
    if x is None:
        return []
    if isinstance(x, (list, tuple)):
        return [str(i) for i in x]
    return [str(x)]


def _pct(loaded: Any, total: Any) -> float:
    try:
        loaded, total = float(loaded or 0), float(total or 0)
    except (TypeError, ValueError):
        return 0.0
    # total <= 0 covers JD's unknown-size cases (0, or -1 sentinel).
    return round(100.0 * loaded / total, 1) if total > 0 else 0.0


class JDClient:
    """Owns one My.JDownloader connection + device handle.

    Lazily connects on first use and, if the relay drops the session mid-call,
    reconnects once and retries. `connector` is the myjdapi factory (swapped for
    a stub in tests).
    """

    def __init__(
        self,
        email: str = "",
        password: str = "",
        device_name: str = "",
        connector: Any = myjdapi.Myjdapi,
        timeout: int = 20,
        mode: str = "relay",
        direct_ip: str = "127.0.0.1",
        direct_port: int = 3128,
    ) -> None:
        self._email = email
        self._password = password
        self._device_name = device_name
        self._connector = connector
        self._timeout = timeout
        self._mode = mode              # "relay" (My.JDownloader) | "direct" (local RemoteAPI)
        self._direct_ip = direct_ip
        self._direct_port = direct_port
        self._jd: Any = None
        self._device: Any = None

    # ---- connection ---------------------------------------------------------
    def connect(self) -> Any:
        jd = self._connector()
        jd.set_app_key(APP_KEY)
        # myjdapi hardcodes a 3s relay timeout (no public setter), which is too
        # aggressive for a slow My.JDownloader round-trip and causes spurious
        # ReadTimeouts. Bump it via the name-mangled attr; if a future myjdapi
        # renames it this just no-ops back to the 3s default.
        setattr(jd, "_Myjdapi__timeout", self._timeout)
        try:
            if self._mode == "direct":
                # Pure-local: JDownloader's built-in RemoteAPI, no cloud relay.
                # Must be enabled in JD (Settings > Advanced Settings > "RemoteAPI"
                # / "Deprecated API"); LAN-only, unauthenticated.
                if not jd.direct_connect(self._direct_ip, self._direct_port):
                    raise JDError(
                        f"Direct connect to {self._direct_ip}:{self._direct_port} "
                        "failed. Enable JDownloader's RemoteAPI (Settings > "
                        "Advanced Settings > search 'RemoteAPI' / 'Deprecated') "
                        "and confirm the port.")
                device = jd.get_device(device_name=self._direct_ip)
            else:
                jd.connect(self._email, self._password)
                jd.update_devices()
                device = jd.get_device(device_name=self._device_name)
        except MYJDDeviceNotFoundException as exc:
            names = _device_names(jd)
            raise JDError(
                f"Device {self._device_name!r} not found in this My.JDownloader "
                f"account. Available: {names or '(none online)'}."
            ) from exc
        except (MYJDException, requests.exceptions.RequestException) as exc:
            # RequestException: myjdapi's GET path (connect/listdevices) is
            # unguarded, so a relay/network failure surfaces as a raw requests
            # error rather than a MYJDException. Wrap both into a clean JDError.
            raise JDError(
                f"Could not connect to My.JDownloader: {exc}. Check "
                "MYJD_EMAIL / MYJD_PASSWORD and that JDownloader is running."
            ) from exc
        self._jd, self._device = jd, device
        return device

    @property
    def device(self) -> Any:
        if self._device is None:
            self.connect()
        return self._device

    def _call(self, namespace: str, method: str, *args: Any) -> Any:
        """Invoke device.<namespace>.<method>(*args), reconnecting once on drop."""
        def run() -> Any:
            return getattr(getattr(self.device, namespace), method)(*args)

        try:
            return run()
        except MYJDConnectionException:
            self._device = None  # force a fresh connect
            self.connect()
            return run()

    # ---- add ----------------------------------------------------------------
    def add_links(
        self,
        urls: list[str],
        package: str | None = None,
        destination_folder: str | None = None,
        priority: str = "DEFAULT",
        extract_password: str | None = None,
        download_password: str | None = None,
        autostart: bool = False,
    ) -> Any:
        params = [{
            "autostart": autostart,
            "links": "\n".join(urls),
            "packageName": package,
            "extractPassword": extract_password,
            "priority": priority,
            "downloadPassword": download_password,
            "destinationFolder": destination_folder,
            "overwritePackagizerRules": False,
        }]
        return self._call("linkgrabber", "add_links", params)

    def add_container(self, container_type: str, content: str) -> Any:
        return self._call("linkgrabber", "add_container", container_type, content)

    # ---- inspect ------------------------------------------------------------
    def list_linkgrabber(self) -> dict:
        packages = self._call("linkgrabber", "query_packages", [{
            "bytesTotal": True, "childCount": True, "enabled": True,
            "hosts": True, "priority": True, "saveTo": True, "status": True,
            "availableOnlineCount": True, "availableOfflineCount": True,
            "maxResults": -1, "startAt": 0,
        }]) or []
        links = self._call("linkgrabber", "query_links", [{
            "bytesTotal": True, "status": True, "enabled": True, "host": True,
            "url": True, "availability": True, "priority": True,
            "maxResults": -1, "startAt": 0,
        }]) or []
        return {
            "collecting": bool(self._call("linkgrabber", "is_collecting")),
            "packages": packages,
            "links": links,
        }

    def list_downloads(self) -> dict:
        packages = self._call("downloads", "query_packages", [{
            "bytesLoaded": True, "bytesTotal": True, "childCount": True,
            "enabled": True, "eta": True, "finished": True, "hosts": True,
            "priority": True, "running": True, "saveTo": True, "speed": True,
            "status": True, "maxResults": -1, "startAt": 0,
        }]) or []
        for p in packages:
            p["progress_pct"] = _pct(p.get("bytesLoaded"), p.get("bytesTotal"))
        return {"packages": packages}

    def status(self) -> dict:
        """Rich overall status from the JD toolbar + update flag."""
        t = self._call("toolbar", "get_status") or {}
        return {
            "state": t.get("state"),
            "running": t.get("running"),
            "paused": t.get("pause"),
            "speed_bps": t.get("speed"),
            "premium": t.get("premium"),
            "speed_limited": bool(t.get("limit")),
            "limit_bps": t.get("limitspeed"),
            "downloaded_current_bytes": t.get("download_current"),
            "downloaded_total_bytes": t.get("download_complete"),
            # is_update_available reads the cached result; update_available()
            # would force a live update-check round-trip on every poll.
            "update_available": bool(self._call("update", "is_update_available")),
        }

    def wait_for(self, package_id: str, timeout_s: int = 60) -> dict:
        """Bounded poll of one download package (hard-capped at 120s).

        Returns one of: finished / failed / stalled / still_running / not_found.
        - finished, failed, stalled are TERMINAL — stop re-polling.
        - still_running means it's actively progressing — re-call to keep waiting.
        'stalled' is returned when the window elapses with the package idle (not
        running) and zero progress — i.e. it's waiting on a captcha / reconnect /
        limit / all-offline links; re-call only if you expect that to clear.
        This stops a caller from re-polling a dead download forever.
        """
        deadline = time.monotonic() + min(max(int(timeout_s), 0), 120)
        want = str(package_id)
        start_loaded: float | None = None
        while True:
            pkg = next((p for p in self.list_downloads()["packages"]
                        if str(p.get("uuid")) == want), None)
            if pkg is None:
                return {"state": "not_found", "package_id": want}
            if pkg.get("finished"):
                return {"state": "finished", "package": pkg}
            if "error" in str(pkg.get("status", "")).lower():
                return {"state": "failed", "package": pkg}
            loaded = float(pkg.get("bytesLoaded") or 0)
            if start_loaded is None:
                start_loaded = loaded
            if time.monotonic() >= deadline:
                # ponytail: stall = idle + no progress this window. Good enough to
                # stop re-polling a dead download; per-link offline detection would
                # be more precise but costs a query_links call per poll.
                stalled = not pkg.get("running") and loaded <= start_loaded
                return {"state": "stalled" if stalled else "still_running",
                        "package": pkg}
            time.sleep(2)

    # ---- transition & run ---------------------------------------------------
    def move_to_downloads(
        self, package_ids: Any = None, link_ids: Any = None
    ) -> Any:
        return self._call(
            "linkgrabber", "move_to_downloadlist", _ids(link_ids), _ids(package_ids)
        )

    def control_downloads(self, action: str) -> dict:
        a = action.lower()
        if a in ("start", "resume"):
            self._call("downloadcontroller", "start_downloads")
        elif a == "stop":
            self._call("downloadcontroller", "stop_downloads")
        elif a == "pause":
            self._call("downloadcontroller", "pause_downloads", True)
        else:
            raise JDError(
                f"Unknown action {action!r}. Use start | stop | pause | resume."
            )
        return {"action": a, "ok": True}

    def force_start(self, package_ids: Any = None, link_ids: Any = None) -> Any:
        return self._call(
            "downloadcontroller", "force_download", _ids(link_ids), _ids(package_ids)
        )

    def set_priority(
        self,
        priority: str,
        stage: str = "linkgrabber",
        package_ids: Any = None,
        link_ids: Any = None,
    ) -> Any:
        if priority not in PRIORITIES:
            raise JDError(
                f"Unknown priority {priority!r}. One of: {', '.join(PRIORITIES)}."
            )
        if stage == "linkgrabber":
            return self._call(
                "linkgrabber", "set_priority",
                priority, _ids(link_ids), _ids(package_ids),
            )
        # Downloads-list priority isn't wrapped by myjdapi → raw action.
        return self.raw_action(
            "/downloadsV2/setPriority",
            [priority, _ids(link_ids), _ids(package_ids)],
        )

    def set_enabled(
        self,
        enabled: bool,
        stage: str = "downloads",
        package_ids: Any = None,
        link_ids: Any = None,
    ) -> Any:
        ns = _stage_ns(stage)
        return self._call(
            ns, "set_enabled", bool(enabled), _ids(link_ids), _ids(package_ids)
        )

    # ---- directories --------------------------------------------------------
    def get_directories(self, package_ids: Any = None) -> dict:
        pkgs = self._call("downloads", "query_packages", [{
            "saveTo": True, "packageUUIDs": _ids(package_ids), "maxResults": -1,
        }]) or []
        return {
            "packages": [
                {"uuid": p.get("uuid"), "name": p.get("name"),
                 "save_to": p.get("saveTo")}
                for p in pkgs
            ],
            "default_download_folder": self._config_get(
                "org.jdownloader.settings.GeneralSettings",
                "DefaultDownloadFolder",
            ),
            "extraction": self._extraction_info(),
        }

    def set_download_dir(self, directory: str, package_ids: Any) -> Any:
        return self._call(
            "downloads", "set_dl_location", directory, _ids(package_ids)
        )

    def set_extraction(
        self,
        enabled: bool | None = None,
        custom_path: str | None = None,
    ) -> dict:
        """Toggle the extraction extension and/or set a custom extract path.

        The enable/disable path is confirmed against the installed myjdapi. The
        `custom_path` keys (CustomExtractionPath / CustomExtractionPathEnabled)
        are UNVERIFIED against this JD build — if they don't match, config.set
        surfaces a clean error. Confirm real keys via `raw_action` on
        /config/list, then adjust. Other settings (auto-extract, delete-after)
        vary by build — reach them via `raw_action`.
        """
        ext_id = self._extraction_ext_id()
        changed: dict[str, Any] = {}
        if enabled is not None and ext_id:
            self._call("extensions", "setEnabled", ext_id, bool(enabled))
            changed["enabled"] = bool(enabled)
        cfg = "org.jdownloader.extensions.extraction.ExtractionConfig"
        if custom_path is not None:
            self._config_set(cfg, "CustomExtractionPath", custom_path)
            self._config_set(cfg, "CustomExtractionPathEnabled", True)
            changed["custom_path"] = custom_path
        return {"changed": changed, "extraction": self._extraction_info()}

    # ---- finish -------------------------------------------------------------
    def remove(
        self,
        stage: str = "downloads",
        package_ids: Any = None,
        link_ids: Any = None,
        from_disk: bool = False,
    ) -> Any:
        ns = _stage_ns(stage)
        if from_disk and ns == "downloads":
            return self._call(
                "downloads", "cleanup",
                "DELETE_ALL", "REMOVE_LINKS_AND_DELETE_FILES", "SELECTED",
                _ids(link_ids), _ids(package_ids),
            )
        return self._call(ns, "remove_links", _ids(link_ids), _ids(package_ids))

    def reset(self, package_ids: Any = None, link_ids: Any = None) -> Any:
        return self._call(
            "downloads", "reset_links", _ids(link_ids), _ids(package_ids)
        )

    # ---- escape hatch -------------------------------------------------------
    def raw_action(
        self, path: str, params: Any = None, http_action: str = "POST"
    ) -> Any:
        """Call any JD API endpoint directly (premium accounts, captcha,
        reconnect, speed-limit, downloads-list priority, ...)."""
        return self.device.action(path, params if params is not None else [],
                                  http_action)

    # ---- composite / ergonomic (v0.2) --------------------------------------
    def download(
        self,
        urls: list[str],
        dest: str | None = None,
        package: str | None = None,
        priority: str = "DEFAULT",
        timeout_s: int = 60,
    ) -> dict:
        """One-shot: add links, auto-move to the queue, start, and return the
        resulting download-queue package (once it lands there). Bounded wait."""
        name = package or ("jdmcp-" + uuid.uuid4().hex[:8])
        # Snapshot existing queue UUIDs so a pre-existing package with the same
        # name (prior run / user re-run) can't be mistaken for the new one.
        before = {p.get("uuid") for p in self.list_downloads()["packages"]}
        self._call("linkgrabber", "add_links", [{
            "autostart": True, "links": "\n".join(urls), "packageName": name,
            "priority": priority, "destinationFolder": dest,
            "overwritePackagizerRules": True,  # keep our name so we can find it
        }])
        deadline = time.monotonic() + min(max(int(timeout_s), 0), 120)
        while True:
            pkg = next((p for p in self.list_downloads()["packages"]
                        if p.get("name") == name and p.get("uuid") not in before),
                       None)
            if pkg:
                return {"started": True, "package": pkg}
            if time.monotonic() >= deadline:
                lg = next((p for p in self.list_linkgrabber()["packages"]
                           if p.get("name") == name), None)
                return {"started": False, "package_name": name,
                        "state": "resolving" if lg else "unknown"}
            time.sleep(1)

    def add_and_track(self, url: str, dest: str | None = None,
                      timeout_s: int = 45, priority: str = "DEFAULT") -> dict:
        """Add ONE url to JD (autostart) and watch it briefly. Returns
        {"outcome": "finished"|"downloading"|"failed", "reason"?, "marker",
        "package"?}. 'downloading' means JD is actively pulling it (hand off to
        wait_for); 'failed' means offline/error/blocked/stalled — the caller can
        remove_tracked(marker) and fall back to another backend."""
        marker = "jdmcp-fb-" + uuid.uuid4().hex[:8]
        self._call("linkgrabber", "add_links", [{
            "autostart": True, "links": url, "packageName": marker,
            "priority": priority, "destinationFolder": dest,
            "overwritePackagizerRules": True,
        }])
        deadline = time.monotonic() + min(max(int(timeout_s), 5), 300)
        reason = "timeout: never started"
        while True:
            dl = next((p for p in self.list_downloads()["packages"]
                       if p.get("name") == marker), None)
            if dl:
                links = self._call("downloads", "query_links", [{
                    "packageUUIDs": [dl["uuid"]], "status": True,
                    "finished": True, "running": True, "speed": True,
                    "bytesLoaded": True, "enabled": True, "maxResults": -1,
                }]) or []
                if links:
                    if all(l.get("finished") for l in links):
                        return {"outcome": "finished", "marker": marker,
                                "package": dl}
                    if any(l.get("running") or (l.get("speed") or 0) > 0
                           or (l.get("bytesLoaded") or 0) > 0 for l in links):
                        return {"outcome": "downloading", "marker": marker,
                                "package": dl}
                    cats = [_download_category(l) for l in links]
                    if all(c in ("error", "blocked") for c in cats):
                        reason = "; ".join(sorted({
                            str(l.get("status")) for l in links
                            if l.get("status")})) or "blocked/error"
                        return {"outcome": "failed", "reason": reason,
                                "marker": marker}
            else:
                lg = next((p for p in self._q_lg_packages()
                           if p.get("name") == marker), None)
                if (lg and not bool(self._call("linkgrabber", "is_collecting"))
                        and (lg.get("childCount") or 0) > 0
                        and (lg.get("availableOnlineCount") or 0) == 0):
                    return {"outcome": "failed", "reason": "offline / no online links",
                            "marker": marker}
            if time.monotonic() >= deadline:
                return {"outcome": "failed", "reason": reason, "marker": marker}
            time.sleep(2)

    def remove_tracked(self, marker: str) -> dict:
        """Remove a marker package (from add_and_track) from both JD lists."""
        dl = [p["uuid"] for p in self.list_downloads()["packages"]
              if p.get("name") == marker]
        if dl:
            self._call("downloads", "remove_links", [], dl)
        lg = [p["uuid"] for p in self._q_lg_packages()
              if p.get("name") == marker]
        if lg:
            self._call("linkgrabber", "remove_links", [], lg)
        return {"removed": marker, "downloads": len(dl), "linkgrabber": len(lg)}

    def check_availability(self, urls: list[str], timeout_s: int = 30) -> dict:
        """Resolve links WITHOUT queueing them: add to the linkgrabber, wait for
        the online/offline check, report per-link availability, then remove the
        probe package so nothing is left behind."""
        marker = "jdmcp-check-" + uuid.uuid4().hex[:8]
        self._call("linkgrabber", "add_links", [{
            "autostart": False, "links": "\n".join(urls), "packageName": marker,
            "priority": "DEFAULT", "overwritePackagizerRules": True,
        }])
        deadline = time.monotonic() + min(max(int(timeout_s), 0), 120)
        pkg_id, timed_out = None, False
        while True:
            if pkg_id is None:
                # Locate our probe package once (name-only; the linkgrabber can
                # hold hundreds of packages, so don't re-pull the full list each
                # poll — after this we only poll the cheap is_collecting bool).
                ours = next((p for p in (self._call(
                    "linkgrabber", "query_packages",
                    [{"name": True, "maxResults": -1}]) or [])
                    if p.get("name") == marker), None)
                if ours:
                    pkg_id = ours.get("uuid")
            # Wait until the crawl settles (is_collecting False) so EVERY link of
            # our package is present before we read — JD adds links incrementally,
            # so reading early yields a partial result (proven live). Also covers
            # the 0-link case: it breaks even when the package has no children.
            # ponytail: is_collecting is device-wide, so heavy concurrent
            # linkgrabber activity makes this wait longer (bounded by timeout);
            # it never returns a partial result.
            if pkg_id is not None and not bool(
                    self._call("linkgrabber", "is_collecting")):
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(1)
        links = []
        if pkg_id is not None:
            links = self._call("linkgrabber", "query_links", [{
                "packageUUIDs": [pkg_id], "availability": True,
                "bytesTotal": True, "url": True, "host": True, "maxResults": -1,
            }]) or []
            try:
                self._call("linkgrabber", "remove_links", [], [pkg_id])
            except (MYJDException, KeyError, TypeError):
                pass  # best-effort cleanup; bounded, and visible via find()
        return {"timed_out": timed_out, "links": [{
            "url": l.get("url"), "name": l.get("name"),
            "availability": l.get("availability"),
            "bytes_total": l.get("bytesTotal"), "host": l.get("host"),
        } for l in links]}

    def find(self, query: str) -> dict:
        """Find packages by name substring across both lists -> uuid + stage."""
        q = query.lower()
        out = []
        for p in self._q_lg_packages():
            if q in str(p.get("name", "")).lower():
                out.append({"uuid": p.get("uuid"), "name": p.get("name"),
                            "stage": "linkgrabber"})
        for p in self.list_downloads()["packages"]:
            if q in str(p.get("name", "")).lower():
                out.append({"uuid": p.get("uuid"), "name": p.get("name"),
                            "stage": "downloads"})
        return {"matches": out}

    def _q_lg_packages(self) -> list:
        return self._call("linkgrabber", "query_packages", [{
            "name": True, "uuid": True, "childCount": True, "status": True,
            "maxResults": -1, "startAt": 0,
        }]) or []

    # ---- accounts (premium hosters) ----------------------------------------
    def list_accounts(self) -> dict:
        return {"accounts": self._call("accounts", "list_accounts") or []}

    def list_premium_hosters(
        self, filter: str | None = None, limit: int = 100
    ) -> dict:
        hosters = self._call("accounts", "list_premium_hoster") or []
        if filter:
            f = filter.lower()
            hosters = [h for h in hosters if f in str(h).lower()]
        return {"total": len(hosters), "hosters": hosters[:limit]}

    def add_account(self, hoster: str, username: str, password: str) -> Any:
        return self._call("accounts", "add_account", hoster, username, password)

    def remove_accounts(self, account_ids: Any) -> Any:
        return self._call("accounts", "remove_accounts", _ids(account_ids))

    def set_account_enabled(self, enabled: bool, account_ids: Any) -> Any:
        method = "enable_accounts" if enabled else "disable_accounts"
        return self._call("accounts", method, _ids(account_ids))

    def refresh_accounts(self, account_ids: Any = None) -> Any:
        if account_ids is None:
            account_ids = [a.get("uuid")
                           for a in (self._call("accounts", "list_accounts") or [])]
        return self._call("accounts", "refresh_accounts", _ids(account_ids))

    # ---- system / resources ------------------------------------------------
    def get_storage_info(self) -> dict:
        drives = self._call("system", "get_storage_info") or []
        for d in drives:
            free, size = d.get("free"), d.get("size")
            # free is not None (not truthiness): free == 0 (disk full) must
            # report 0.0, not None — that's the state this tool exists to catch.
            d["free_gb"] = round(free / 1024 ** 3, 1) if free is not None else None
            d["used_pct"] = (round(100 * (size - free) / size, 1)
                             if free is not None and size else None)
        return {"drives": drives}

    def restart_jd(self) -> Any:
        return self._call("system", "restart_jd")

    # ---- speed limit -------------------------------------------------------
    def get_speed_limit(self) -> dict:
        t = self._call("toolbar", "get_status") or {}
        return {"enabled": bool(t.get("limit")), "limit_bps": t.get("limitspeed")}

    def set_speed_limit(
        self, enabled: bool, bytes_per_sec: int | None = None
    ) -> dict:
        self._call("toolbar",
                   "enable_downloadSpeedLimit" if enabled
                   else "disable_downloadSpeedLimit")
        if bytes_per_sec is not None:
            self._config_set("org.jdownloader.settings.GeneralSettings",
                             "DownloadSpeedLimit", int(bytes_per_sec))
        return self.get_speed_limit()

    # ---- captcha (human-in-the-loop) ---------------------------------------
    def list_captchas(self) -> dict:
        return {"captchas": self._call("captcha", "list") or []}

    def get_captcha(self, captcha_id: str) -> Any:
        return self._call("captcha", "get", captcha_id)

    def answer_captcha(self, captcha_id: str, solution: str) -> Any:
        return self._call("captcha", "solve", captcha_id, solution)

    # ---- misc --------------------------------------------------------------
    def reconnect(self) -> Any:
        return self._call("reconnect", "do_reconnect")

    # ---- config (generic settings access, ~2200 keys) ----------------------
    def get_config(self, interface: str, key: str) -> dict:
        try:
            value = self._call("config", "get", interface, None, key)
        except (KeyError, TypeError) as exc:
            raise JDError(f"config get failed for {interface}/{key} "
                          "(unknown interface or key?)") from exc
        return {"interface": interface, "key": key, "value": value}

    def list_config(self, filter: str | None = None, limit: int = 200) -> dict:
        entries = self._call("config", "list") or []
        if filter:
            f = filter.lower()
            entries = [e for e in entries if f in
                       f"{e.get('interfaceName', '')}.{e.get('key', '')}".lower()]
        return {"total": len(entries), "entries": [
            {"interface": e.get("interfaceName"), "key": e.get("key"),
             "value": e.get("value")} for e in entries[:limit]]}

    def set_config(self, interface: str, key: str, value: Any) -> dict:
        try:
            self._call("config", "set", interface, None, key, value)
        except (KeyError, TypeError) as exc:
            raise JDError(f"config set failed for {interface}/{key} "
                          "(unknown interface or key?)") from exc
        # Write succeeded; re-read to confirm, but don't let a transient read
        # failure masquerade as a write failure — return the value we set.
        try:
            value = self._call("config", "get", interface, None, key)
        except (KeyError, TypeError):
            pass
        return {"interface": interface, "key": key, "value": value}

    # ---- list cleanup ------------------------------------------------------
    def clear_linkgrabber(self, backup: bool = True) -> dict:
        """Clear the ENTIRE linkgrabber. By default (backup=True) it first saves
        every link URL to a backup file, so the wipe is recoverable via
        restore_linkgrabber(backup_file)."""
        backup_file, count = None, 0
        if backup:
            links = self._call("linkgrabber", "query_links",
                               [{"url": True, "maxResults": -1}]) or []
            urls = [l.get("url") for l in links if l.get("url")]
            count = len(urls)
            if urls:
                backup_file = _write_backup("linkgrabber", urls)
        self._call("linkgrabber", "clear_list")
        return {"cleared": "linkgrabber", "backed_up": count,
                "backup_file": backup_file}

    def restore_linkgrabber(self, backup_file: str) -> dict:
        """Re-add links from a backup file written by clear_linkgrabber."""
        try:
            with open(backup_file, encoding="utf-8") as f:
                urls = [ln.strip() for ln in f if ln.strip()]
        except OSError as exc:
            raise JDError(f"Cannot read backup file {backup_file}: {exc}") from exc
        if urls:
            self.add_links(urls)
        return {"restored": len(urls), "backup_file": backup_file}

    _CLEAN_ACTIONS = {
        "finished": "DELETE_FINISHED", "offline": "DELETE_OFFLINE",
        "failed": "DELETE_FAILED", "disabled": "DELETE_DISABLED",
        "all": "DELETE_ALL",
    }

    def clean_downloads(self, what: str = "finished") -> dict:
        """Remove a category of links from the download list (files kept on
        disk): finished | offline | failed | disabled | all."""
        action = self._CLEAN_ACTIONS.get(what)
        if action is None:
            raise JDError(f"Unknown clean target {what!r}. One of: "
                          f"{', '.join(self._CLEAN_ACTIONS)}.")
        self._call("downloads", "cleanup", action,
                   "REMOVE_LINKS_ONLY", "ALL", [], [])
        return {"cleaned": what}

    def monitor(self, active_limit: int = 15) -> dict:
        """Live snapshot for polling: overall state + speed, download counts
        bucketed into downloading / pending / done / stopped / error / blocked,
        the currently-active downloads (progress/speed/eta), and which hosts are
        blocked. One call to watch a queue's health over time."""
        st = self.status()
        links = self._call("downloads", "query_links", [{
            "status": True, "finished": True, "host": True, "enabled": True,
            "running": True, "speed": True, "bytesLoaded": True,
            "bytesTotal": True, "eta": True, "maxResults": -1}]) or []
        counts: Counter = Counter()
        blocked_hosts: Counter = Counter()
        active = []
        for l in links:
            cat = _download_category(l)
            counts[cat] += 1
            if cat == "blocked":
                blocked_hosts[str(l.get("host", ""))] += 1
            elif cat == "downloading" and len(active) < active_limit:
                active.append({
                    "name": l.get("name"), "host": l.get("host"),
                    "progress_pct": _pct(l.get("bytesLoaded"), l.get("bytesTotal")),
                    "speed_bps": l.get("speed"), "eta_s": l.get("eta")})
        counts_out = {k: counts.get(k, 0) for k in
                      ("downloading", "pending", "done", "stopped",
                       "error", "blocked")}
        blocked_out = dict(blocked_hosts.most_common(8))
        captchas = len(self._call("captcha", "list") or [])
        dialogs = len(self._call("dialogs", "list") or [])
        # signature over the change-relevant fields only (NOT live progress %),
        # so a poller can emit ONLY when a status bucket actually changes or a
        # captcha/dialog appears — for autonomous, quiet-until-something-happens
        # monitoring. Progress-only ticks keep the same signature.
        sig_src = json.dumps({"state": st["state"], "counts": counts_out,
                              "blocked_by_host": blocked_out,
                              "captchas": captchas, "dialogs": dialogs},
                             sort_keys=True)
        return {
            "state": st["state"], "speed_bps": st["speed_bps"],
            "counts": counts_out,
            "active": active,
            "blocked_by_host": blocked_out,
            "captchas_pending": captchas,
            "dialogs_pending": dialogs,
            "signature": hashlib.md5(sig_src.encode()).hexdigest()[:12],
        }

    def wait_for_change(self, since: str | None = None, timeout_s: int = 600,
                        poll_s: int = 15) -> dict:
        """Block until the queue's monitor() signature changes, then return the
        new snapshot — or return {"changed": False, "timed_out": True} after
        timeout_s. The MCP does the polling server-side, so the caller spends no
        tokens while waiting; it only gets a result when something actually
        changed (a status bucket shifts, a new blocked host, a captcha/dialog).

        `since`: the signature you last saw (from a prior monitor()/wait_for_change).
        Omit it to baseline on the current state and wait for the NEXT change.
        `timeout_s` is capped at 3600; the MCP client may enforce a shorter
        tool-call limit, in which case just call again to keep waiting.
        """
        deadline = time.monotonic() + min(max(int(timeout_s), 0), 3600)
        poll = max(int(poll_s), 5)
        base = since if since is not None else self.monitor()["signature"]
        while True:
            snap = self.monitor()
            if snap["signature"] != base:
                return {"changed": True, "snapshot": snap}
            if time.monotonic() >= deadline:
                return {"changed": False, "timed_out": True,
                        "signature": snap["signature"], "snapshot": snap}
            time.sleep(poll)

    def recommend(self) -> dict:
        """Turn the current queue state into prioritized, actionable fixes — the
        troubleshooting knowledge (offline links, anti-bot/plugin hosts, captchas,
        stopped-with-pending, low disk, bad accounts) encoded as recommendations
        an agent can act on. Priority 1 = most urgent."""
        m = self.monitor()
        c = m["counts"]
        recs: list[dict] = []
        if m["captchas_pending"]:
            recs.append({"priority": 1,
                         "issue": f"{m['captchas_pending']} captcha(s) waiting",
                         "action": "get_captcha then answer_captcha",
                         "why": "A human-solvable captcha is blocking downloads."})
        if c["error"]:
            recs.append({"priority": 1, "issue": f"{c['error']} dead/errored links",
                         "action": "clean_downloads", "args": {"what": "offline"},
                         "why": "Offline/'File not found' links never download and "
                                "clog the queue."})
        if c["blocked"]:
            host, n = next(iter(m["blocked_by_host"].items()),
                           ("?", c["blocked"]))
            recs.append({"priority": 2,
                         "issue": f"{n} links blocked (host {host})",
                         "action": "update_jd, else disable that host's links",
                         "why": "Anti-bot / outdated-plugin hosts premature-stop "
                                "and stall the queue. Try update_jd; if it "
                                "persists, set_enabled(false) those links."})
        if m["dialogs_pending"]:
            recs.append({"priority": 2,
                         "issue": f"{m['dialogs_pending']} dialog(s) waiting",
                         "action": "list_dialogs then answer_dialog",
                         "why": "JD is waiting on an interactive prompt."})
        if m["state"] != "RUNNING" and c["pending"] and not c["downloading"]:
            recs.append({"priority": 3,
                         "issue": "queue stopped with pending links",
                         "action": "control_downloads", "args": {"action": "start"},
                         "why": "There are startable links but the controller is "
                                "stopped."})
        try:
            low = [d["path"] for d in self.get_storage_info()["drives"]
                   if (d.get("free_gb") or 1e9) < 5]
            if low:
                recs.append({"priority": 2, "issue": f"low disk: {low}",
                             "action": "free space or set_download_dir elsewhere",
                             "why": "Downloads can fail when the target drive fills."})
        except MYJDException:
            pass
        try:
            bad = [a.get("hostname") for a in self.list_accounts()["accounts"]
                   if not a.get("valid") or not a.get("enabled")]
            if bad:
                recs.append({"priority": 3,
                             "issue": f"account(s) invalid/disabled: {bad}",
                             "action": "refresh_accounts or set_account_enabled",
                             "why": "A premium host won't work without a valid, "
                                    "enabled account."})
        except MYJDException:
            pass
        recs.sort(key=lambda r: r["priority"])
        return {"state": m["state"], "speed_bps": m["speed_bps"],
                "recommendations": recs,
                "summary": recs[0]["issue"] if recs
                else "queue healthy — nothing to do"}

    def diagnose_queue(self, top: int = 15) -> dict:
        """One-shot health summary of the download queue: totals, and the
        unfinished links bucketed by status and by host, plus pending captcha/
        dialog counts. Built to explain a stuck queue without dumping every link.
        """
        pkgs = self._call("downloads", "query_packages", [{
            "finished": True, "maxResults": -1}]) or []
        links = self._call("downloads", "query_links", [{
            "status": True, "finished": True, "host": True, "enabled": True,
            "maxResults": -1}]) or []
        unfin = [l for l in links if not l.get("finished")]
        return {
            "packages_total": len(pkgs),
            "packages_unfinished": sum(1 for p in pkgs if not p.get("finished")),
            "links_total": len(links),
            "links_unfinished": len(unfin),
            "by_status": dict(Counter(
                str(l.get("status", "")) for l in unfin).most_common(top)),
            "by_host": dict(Counter(
                str(l.get("host", "")) for l in unfin).most_common(top)),
            "captchas_pending": len(self._call("captcha", "list") or []),
            "dialogs_pending": len(self._call("dialogs", "list") or []),
        }

    def update_jd(self) -> Any:
        """Apply an available JDownloader update and restart it (disruptive)."""
        return self._call("update", "restart_and_update")

    # ---- variants (multi-quality links, e.g. YouTube) ----------------------
    def get_variants(self, link_id: str) -> dict:
        try:
            v = self._call("linkgrabber", "get_variants", [str(link_id)])
        except MYJDInternalServerErrorException:
            # JD 500s on links that aren't variant-capable (verified live).
            return {"variants": [], "note": "link has no variants"}
        return {"variants": v or []}

    def set_variant(self, link_id: str, variant_id: str) -> Any:
        # myjdapi's set_variant is an unimplemented stub -> call JD directly.
        # Endpoint path + param shape are a naming-convention guess, unverified
        # against a live JD.
        return self.raw_action("/linkgrabberv2/setVariant",
                               [str(link_id), variant_id])

    # ---- organize ----------------------------------------------------------
    def rename(self, new_name: str, package_id: str | None = None,
               link_id: str | None = None) -> Any:
        if package_id is not None:
            return self._call("linkgrabber", "rename_package",
                              str(package_id), new_name)
        if link_id is not None:
            return self._call("linkgrabber", "rename_link",
                              str(link_id), new_name)
        raise JDError("rename needs a package_id or link_id.")

    def move_to_new_package(self, new_name: str, package_ids: Any = None,
                            link_ids: Any = None, dest: str | None = None,
                            stage: str = "linkgrabber") -> Any:
        return self._call(_stage_ns(stage), "move_to_new_package",
                          _ids(link_ids), _ids(package_ids), new_name, dest)

    def get_download_urls(self, package_ids: Any = None,
                          link_ids: Any = None) -> dict:
        # JD's /getDownloadUrls rejects every UrlDisplayType we can supply
        # (BAD_PARAMETERS, verified live). query_links already returns each
        # link's 'url', so read it from there instead.
        q: dict = {"url": True, "maxResults": -1}
        if package_ids:
            q["packageUUIDs"] = _ids(package_ids)
        links = self._call("linkgrabber", "query_links", [q]) or []
        if link_ids:
            want = set(_ids(link_ids))
            links = [l for l in links if str(l.get("uuid")) in want]
        return {"urls": [{"uuid": l.get("uuid"), "name": l.get("name"),
                          "url": l.get("url")} for l in links]}

    # ---- extensions --------------------------------------------------------
    def list_extensions(self) -> dict:
        return {"extensions": self._call("extensions", "list", [{
            "id": True, "name": True, "installed": True, "enabled": True,
            "description": True}]) or []}

    def set_extension_enabled(self, extension_id: str, enabled: bool) -> dict:
        self._call("extensions", "setEnabled", extension_id, bool(enabled))
        return {"extension_id": extension_id, "enabled": bool(enabled)}

    # ---- dialogs (interactive JD prompts) ----------------------------------
    def list_dialogs(self) -> dict:
        return {"dialogs": self._call("dialogs", "list") or []}

    def get_dialog(self, dialog_id: str) -> Any:
        return self._call("dialogs", "get", dialog_id)

    def answer_dialog(self, dialog_id: str, data: dict) -> Any:
        return self._call("dialogs", "answer", dialog_id, data)

    # ---- basic-auth accounts (FTP / HTTP direct auth) ----------------------
    def list_basic_auth(self) -> dict:
        return {"basic_auth": self._call("accounts", "list_basic_auth") or []}

    def add_basic_auth(self, auth_type: str, hostmask: str, username: str,
                       password: str) -> Any:
        return self._call("accounts", "add_basic_auth", auth_type, hostmask,
                          username, password)

    def remove_basic_auth(self, auth_ids: Any) -> Any:
        return self._call("accounts", "remove_basic_auths", _ids(auth_ids))

    def set_account_credentials(self, account_id: str, username: str,
                                password: str) -> Any:
        return self._call("accounts", "set_user_name_and_password",
                          str(account_id), username, password)

    def get_premium_hoster_url(self, hoster: str) -> dict:
        return {"hoster": hoster, "url": self._call(
            "accounts", "get_premium_hoster_url", hoster)}

    # ---- config / extraction helpers ---------------------------------------
    def _config_get(self, interface: str, key: str) -> Any:
        # Best-effort read. myjdapi's action() does response['data'] blindly, so
        # an error-shaped response (bad key / interface unavailable) surfaces as a
        # raw KeyError/TypeError, not a MYJDException — swallow all of them.
        try:
            return self._call("config", "get", interface, None, key)
        except (MYJDException, KeyError, TypeError):
            return None

    def _config_set(self, interface: str, key: str, value: Any) -> Any:
        return self._call("config", "set", interface, None, key, value)

    def _extraction_ext_id(self) -> str | None:
        try:
            exts = self._call("extensions", "list", [{
                "id": True, "name": True, "installed": True, "enabled": True,
            }]) or []
        except (MYJDException, KeyError, TypeError):
            return None
        for e in exts:
            blob = f"{e.get('id', '')}{e.get('name', '')}".lower()
            if "extraction" in blob:
                return e.get("id")
        return None

    def _extraction_info(self) -> dict:
        ext_id = self._extraction_ext_id()
        if not ext_id:
            # No extraction extension -> don't probe ExtractionConfig at all.
            return {"extension_id": None, "installed": False, "enabled": False}
        return {
            "extension_id": ext_id,
            "installed": True,
            "enabled": bool(self._call("extensions", "isEnabled", ext_id)),
            "custom_path": self._config_get(
                "org.jdownloader.extensions.extraction.ExtractionConfig",
                "CustomExtractionPath"),
            "custom_path_enabled": self._config_get(
                "org.jdownloader.extensions.extraction.ExtractionConfig",
                "CustomExtractionPathEnabled"),
            # These config keys are guessed; None may mean "unset" OR "wrong key".
            "custom_path_keys_unverified": True,
        }


def _write_backup(kind: str, urls: list[str]) -> str:
    """Write URLs to a timestamped backup file under the OS temp dir."""
    d = os.path.join(tempfile.gettempdir(), "jdmcp-backups")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{kind}-{int(time.time())}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(urls))
    return path


def _download_category(l: dict) -> str:
    """Bucket a JD download link into a human status category:
    done | stopped | downloading | error | blocked | pending."""
    if l.get("finished"):
        return "done"          # 100% / completed
    if not l.get("enabled"):
        return "stopped"       # disabled / parked
    if l.get("running") or (l.get("speed") or 0) > 0:
        return "downloading"
    s = str(l.get("status", "")).lower()
    if any(k in s for k in ("not found", "error", "fatal", "forbidden",
                            "offline")):
        return "error"
    if any(k in s for k in ("captcha", "bot", "blocked", "plugin outdated",
                            "wait", "limit reached", "temp. unavailable",
                            "premature")):
        return "blocked"
    return "pending"           # idle / queued


def _stage_ns(stage: str) -> str:
    if stage == "linkgrabber":
        return "linkgrabber"
    if stage == "downloads":
        return "downloads"
    raise JDError(f"Unknown stage {stage!r}. Use 'linkgrabber' or 'downloads'.")


def _device_names(jd: Any) -> list[str]:
    try:
        return [d.get("name") for d in (jd.list_devices() or [])]
    except MYJDException:
        return []


def load_env(path: str | None = None) -> None:
    """Minimal stdlib .env loader: KEY=VALUE lines -> os.environ, without
    overriding existing vars. Skips blanks/comments, strips one layer of matching
    surrounding quotes. Not a full dotenv implementation — enough for this
    project's simple .env, and keeps the dependency list to essentials.
    """
    import os

    if path is None:
        d = os.getcwd()
        while True:
            cand = os.path.join(d, ".env")
            if os.path.isfile(cand):
                path = cand
                break
            parent = os.path.dirname(d)
            if parent == d:
                return  # no .env found upward; rely on the real environment
            d = parent
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key, val = key.strip(), val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                if key:
                    os.environ.setdefault(key, val)
    except FileNotFoundError:
        pass
