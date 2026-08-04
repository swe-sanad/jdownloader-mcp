"""FastMCP server exposing the JDownloader download lifecycle as tools.

Thin glue only: every tool delegates to a single JDClient (built lazily from
env) and is guarded so a myjdapi error becomes a clean {"ok": False, "error"}
instead of a traceback. See docs/ for the lifecycle model and API reference.
"""
from __future__ import annotations

import os
from typing import Any, Callable

import requests
from mcp.server.fastmcp import FastMCP
from yt_dlp.utils import DownloadError

from .client import JDClient, JDError, load_env
from .ytdlp import ytdlp_download as _ytdlp_download, is_video_host
from myjdapi import MYJDException

load_env()

mcp = FastMCP(
    "jdownloader",
    instructions=(
        "Drive a local JDownloader 2 instance through its full download "
        "lifecycle. Links first enter the LINKGRABBER (add_links / add_container, "
        "inspect with list_linkgrabber), then move to the DOWNLOADS queue "
        "(move_to_downloads), where you start/force/track them. IDs come from the "
        "list_* tools' 'uuid' fields; most tools take package_ids/link_ids and a "
        "'stage'. Downloads run for minutes/hours: poll list_downloads/status; "
        "wait_for is only a bounded (<=120s) convenience."
    ),
)

_client: JDClient | None = None


def _get_client() -> JDClient:
    global _client
    if _client is None:
        mode = (os.environ.get("MYJD_CONNECT_MODE") or "relay").lower()
        if mode == "direct":
            # Local RemoteAPI — no My.JDownloader account needed.
            _client = JDClient(
                mode="direct",
                direct_ip=os.environ.get("MYJD_DIRECT_IP") or "127.0.0.1",
                direct_port=int(os.environ.get("MYJD_DIRECT_PORT") or "3128"),
            )
        else:
            email = os.environ.get("MYJD_EMAIL")
            password = os.environ.get("MYJD_PASSWORD")
            device = os.environ.get("MYJD_DEVICE")
            missing = [k for k, v in
                       {"MYJD_EMAIL": email, "MYJD_PASSWORD": password,
                        "MYJD_DEVICE": device}.items() if not v]
            if missing:
                raise JDError(
                    "Missing env var(s): " + ", ".join(missing)
                    + ". Set them (e.g. in .env) to your My.JDownloader login "
                    "and the JDownloader device name. (Or set "
                    "MYJD_CONNECT_MODE=direct for a local-only RemoteAPI "
                    "connection.)")
            _client = JDClient(email, password, device)
    return _client


def _run(fn: Callable[[], Any]) -> Any:
    """Execute a client call, converting known failures into a clean error dict."""
    try:
        return {"ok": True, "result": fn()}
    except (JDError, MYJDException, requests.exceptions.RequestException,
            DownloadError) as exc:
        # RequestException catches myjdapi's unguarded GET path (lazy connect,
        # raw_action GET); DownloadError catches yt-dlp failures — both return a
        # clean dict instead of a traceback.
        return {"ok": False, "error": str(exc)}


# --- add ---------------------------------------------------------------------
@mcp.tool()
def add_links(
    urls: list[str],
    package: str | None = None,
    destination_folder: str | None = None,
    priority: str = "DEFAULT",
    extract_password: str | None = None,
    download_password: str | None = None,
    autostart: bool = False,
) -> dict:
    """Add URLs to the linkgrabber. autostart=True moves them straight to the
    download queue once resolved. priority: HIGHEST..LOWEST."""
    return _run(lambda: _get_client().add_links(
        urls, package, destination_folder, priority,
        extract_password, download_password, autostart,
    ))


@mcp.tool()
def add_container(container_type: str, content: str) -> dict:
    """Add a link container (container_type: DLC | RSDF | CCF) by its content."""
    return _run(lambda: _get_client().add_container(container_type, content))


# --- inspect -----------------------------------------------------------------
@mcp.tool()
def list_linkgrabber() -> dict:
    """List linkgrabber packages+links (online/offline status) and whether JD is
    still collecting. Use the 'uuid' fields to act on items."""
    return _run(lambda: _get_client().list_linkgrabber())


@mcp.tool()
def list_downloads() -> dict:
    """List download-queue packages with progress_pct, speed, ETA, status, and
    save path ('saveTo'). The workhorse for polling."""
    return _run(lambda: _get_client().list_downloads())


@mcp.tool()
def status() -> dict:
    """Overall dashboard: state, running/paused, aggregate speed (bytes/s),
    premium, speed-limit state, bytes downloaded, and update_available."""
    return _run(lambda: _get_client().status())


@mcp.tool()
def wait_for(package_id: str, timeout_s: int = 60) -> dict:
    """Bounded poll of one download package (cap 120s). Returns one of
    finished / failed / stalled / still_running / not_found. finished, failed
    and stalled are terminal; re-call only on still_running."""
    return _run(lambda: _get_client().wait_for(package_id, timeout_s))


# --- transition & run --------------------------------------------------------
@mcp.tool()
def move_to_downloads(
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
) -> dict:
    """Promote resolved linkgrabber items to the download queue."""
    return _run(lambda: _get_client().move_to_downloads(package_ids, link_ids))


@mcp.tool()
def control_downloads(action: str) -> dict:
    """Global queue control. action: start | stop | pause | resume."""
    return _run(lambda: _get_client().control_downloads(action))


@mcp.tool()
def force_start(
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
) -> dict:
    """Force the given items to download now, bypassing queue/connection limits."""
    return _run(lambda: _get_client().force_start(package_ids, link_ids))


@mcp.tool()
def set_priority(
    priority: str,
    stage: str = "linkgrabber",
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
) -> dict:
    """Set priority (HIGHEST..LOWEST) on items in the given stage
    (linkgrabber | downloads)."""
    return _run(lambda: _get_client().set_priority(
        priority, stage, package_ids, link_ids))


@mcp.tool()
def set_enabled(
    enabled: bool,
    stage: str = "downloads",
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
) -> dict:
    """Enable/disable items in the given stage (linkgrabber | downloads)."""
    return _run(lambda: _get_client().set_enabled(
        enabled, stage, package_ids, link_ids))


# --- directories -------------------------------------------------------------
@mcp.tool()
def get_directories(package_ids: list[str] | None = None) -> dict:
    """Per-package save paths + the default download folder + extraction
    settings (extension enabled, custom extract path)."""
    return _run(lambda: _get_client().get_directories(package_ids))


@mcp.tool()
def set_download_dir(directory: str, package_ids: list[str]) -> dict:
    """Set the download directory for the given download-queue packages."""
    return _run(lambda: _get_client().set_download_dir(directory, package_ids))


@mcp.tool()
def set_extraction(
    enabled: bool | None = None,
    custom_path: str | None = None,
) -> dict:
    """Toggle the extraction extension and/or set a custom extract path."""
    return _run(lambda: _get_client().set_extraction(enabled, custom_path))


# --- finish ------------------------------------------------------------------
@mcp.tool()
def remove(
    stage: str = "downloads",
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
    from_disk: bool = False,
) -> dict:
    """Remove items from a list. from_disk=True (downloads only) also deletes the
    files from disk."""
    return _run(lambda: _get_client().remove(
        stage, package_ids, link_ids, from_disk))


@mcp.tool()
def reset(
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
) -> dict:
    """Reset download-queue items so they re-download from scratch."""
    return _run(lambda: _get_client().reset(package_ids, link_ids))


# --- escape hatch ------------------------------------------------------------
@mcp.tool()
def raw_action(
    path: str,
    params: list | None = None,
    http_action: str = "POST",
) -> dict:
    """Call any JD API endpoint not wrapped above (e.g. premium accounts,
    captcha, reconnect, speed-limit). path like '/downloadsV2/setPriority';
    params is the positional argument list that endpoint expects."""
    return _run(lambda: _get_client().raw_action(path, params, http_action))


# --- composite / ergonomic ---------------------------------------------------
@mcp.tool()
def download(
    urls: list[str],
    dest: str | None = None,
    package: str | None = None,
    priority: str = "DEFAULT",
) -> dict:
    """One-shot download: add URLs, auto-move to the queue, start, and return the
    resulting download package. The common case in a single call."""
    return _run(lambda: _get_client().download(urls, dest, package, priority))


@mcp.tool()
def check_availability(urls: list[str]) -> dict:
    """Check whether URLs are online (and their size) WITHOUT queueing them.
    Resolves in the linkgrabber, reports per-link availability, then cleans up."""
    return _run(lambda: _get_client().check_availability(urls))


@mcp.tool()
def find(query: str) -> dict:
    """Find packages by name substring across both lists -> uuid + stage."""
    return _run(lambda: _get_client().find(query))


# --- accounts (premium hosters) ----------------------------------------------
@mcp.tool()
def list_accounts() -> dict:
    """List premium/hoster accounts: hostname, username, valid, traffic left,
    expiry (-1 = unlimited/none), enabled, uuid."""
    return _run(lambda: _get_client().list_accounts())


@mcp.tool()
def list_premium_hosters(filter: str | None = None, limit: int = 100) -> dict:
    """List hosters JDownloader supports (optionally filtered by substring)."""
    return _run(lambda: _get_client().list_premium_hosters(filter, limit))


@mcp.tool()
def add_account(hoster: str, username: str, password: str) -> dict:
    """Add a premium/hoster account. The password is a hoster credential
    supplied by the user; it travels through the My.JDownloader relay
    (end-to-end encrypted) to your JDownloader instance and is never stored by
    this server."""
    return _run(lambda: _get_client().add_account(hoster, username, password))


@mcp.tool()
def remove_accounts(account_ids: list[str]) -> dict:
    """Remove hoster accounts by uuid. Irreversible — re-adding requires the
    credentials again."""
    return _run(lambda: _get_client().remove_accounts(account_ids))


@mcp.tool()
def set_account_enabled(enabled: bool, account_ids: list[str]) -> dict:
    """Enable or disable hoster accounts by uuid. Disabling can stop in-flight
    premium downloads that rely on the account."""
    return _run(lambda: _get_client().set_account_enabled(enabled, account_ids))


@mcp.tool()
def refresh_accounts(account_ids: list[str] | None = None) -> dict:
    """Refresh hoster account status/traffic (all accounts if none given)."""
    return _run(lambda: _get_client().refresh_accounts(account_ids))


# --- system / resources ------------------------------------------------------
@mcp.tool()
def get_storage_info() -> dict:
    """Free/total disk per drive (with free_gb and used_pct) — check before a
    large download."""
    return _run(lambda: _get_client().get_storage_info())


@mcp.tool()
def restart_jd() -> dict:
    """Restart the JDownloader application (recovery)."""
    return _run(lambda: _get_client().restart_jd())


# --- speed limit -------------------------------------------------------------
@mcp.tool()
def get_speed_limit() -> dict:
    """Current download speed-limit state: enabled + limit in bytes/s."""
    return _run(lambda: _get_client().get_speed_limit())


@mcp.tool()
def set_speed_limit(enabled: bool, bytes_per_sec: int | None = None) -> dict:
    """Enable/disable the download speed limit and optionally set it (bytes/s)."""
    return _run(lambda: _get_client().set_speed_limit(enabled, bytes_per_sec))


# --- captcha (human-in-the-loop) ---------------------------------------------
@mcp.tool()
def list_captchas() -> dict:
    """List captchas JDownloader is currently waiting on."""
    return _run(lambda: _get_client().list_captchas())


@mcp.tool()
def get_captcha(captcha_id: str) -> dict:
    """Fetch a pending captcha (image data) for a human to solve."""
    return _run(lambda: _get_client().get_captcha(captcha_id))


@mcp.tool()
def answer_captcha(captcha_id: str, solution: str) -> dict:
    """Submit a human-provided solution for a pending captcha."""
    return _run(lambda: _get_client().answer_captcha(captcha_id, solution))


# --- misc --------------------------------------------------------------------
@mcp.tool()
def reconnect() -> dict:
    """Trigger a router reconnect to get a new IP (resets some hoster limits)."""
    return _run(lambda: _get_client().reconnect())


# --- config (generic settings access) ----------------------------------------
@mcp.tool()
def get_config(interface: str, key: str) -> dict:
    """Read one JDownloader config value. `interface` is a settings interface
    name (e.g. org.jdownloader.settings.GeneralSettings); find keys with
    list_config."""
    return _run(lambda: _get_client().get_config(interface, key))


@mcp.tool()
def list_config(filter: str | None = None, limit: int = 200) -> dict:
    """List JD config entries (interface/key/value), optionally filtered by
    substring. JD exposes ~2200 keys — always pass a filter and expect `total`
    to exceed `limit`."""
    return _run(lambda: _get_client().list_config(filter, limit))


@mcp.tool()
def set_config(interface: str, key: str, value: str | int | bool) -> dict:
    """Write one JDownloader config value; returns the re-read value. Use
    list_config/get_config first to confirm the exact interface + key."""
    return _run(lambda: _get_client().set_config(interface, key, value))


# --- list cleanup ------------------------------------------------------------
@mcp.tool()
def clear_linkgrabber(backup: bool = True) -> dict:
    """Clear the ENTIRE linkgrabber list. With backup=True (default) it first
    saves every link URL to a backup file (returned as backup_file) so the wipe
    is recoverable via restore_linkgrabber."""
    return _run(lambda: _get_client().clear_linkgrabber(backup))


@mcp.tool()
def restore_linkgrabber(backup_file: str) -> dict:
    """Re-add links from a backup file written by clear_linkgrabber."""
    return _run(lambda: _get_client().restore_linkgrabber(backup_file))


@mcp.tool()
def recommend() -> dict:
    """Turn the current queue state into prioritized, actionable fixes (offline
    links, anti-bot/plugin hosts, waiting captchas, stopped-with-pending, low
    disk, bad accounts). Priority 1 = most urgent. The 'what should I do?' tool."""
    return _run(lambda: _get_client().recommend())


@mcp.tool()
def clean_downloads(what: str = "finished") -> dict:
    """Remove a category of links from the download list (files stay on disk):
    what = finished | offline | failed | disabled | all. Use 'offline' to purge
    dead 'File not found' links clogging a stuck queue."""
    return _run(lambda: _get_client().clean_downloads(what))


@mcp.tool()
def monitor() -> dict:
    """Live monitoring snapshot for polling: overall state + speed, download
    counts bucketed by category (downloading / pending / done / stopped / error /
    blocked), the currently-active downloads with progress/speed/eta, and which
    hosts are blocked. The one call to watch a queue's health over time."""
    return _run(lambda: _get_client().monitor())


@mcp.tool()
def wait_for_change(since: str | None = None, timeout_s: int = 600,
                    poll_s: int = 15) -> dict:
    """Block (server-side) until the queue status changes, then return the new
    monitor snapshot — or {changed: false, timed_out: true} after timeout_s.
    The MCP polls internally, so you spend NO tokens while waiting and only get
    woken on a real change. Pass `since` = the last signature you saw; omit to
    baseline on the current state. Call again after a timeout to keep waiting."""
    return _run(lambda: _get_client().wait_for_change(since, timeout_s, poll_s))


@mcp.tool()
def diagnose_queue() -> dict:
    """One-shot health summary of the download queue: totals, unfinished links
    bucketed by status and host, and pending captcha/dialog counts. The fast way
    to understand WHY a queue is stuck without dumping every link."""
    return _run(lambda: _get_client().diagnose_queue())


@mcp.tool()
def update_jd() -> dict:
    """Apply an available JDownloader update and restart it. Disruptive —
    downloads pause during the restart."""
    return _run(lambda: _get_client().update_jd())


# --- variants (multi-quality links) ------------------------------------------
@mcp.tool()
def get_variants(link_id: str) -> dict:
    """List the variants (audio/video/quality) of a multi-variant link."""
    return _run(lambda: _get_client().get_variants(link_id))


@mcp.tool()
def set_variant(link_id: str, variant_id: str) -> dict:
    """Select a variant (from get_variants) for a multi-variant link."""
    return _run(lambda: _get_client().set_variant(link_id, variant_id))


# --- organize ----------------------------------------------------------------
@mcp.tool()
def rename(new_name: str, package_id: str | None = None,
           link_id: str | None = None) -> dict:
    """Rename a linkgrabber package (package_id) or link (link_id)."""
    return _run(lambda: _get_client().rename(new_name, package_id, link_id))


@mcp.tool()
def move_to_new_package(
    new_name: str,
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
    dest: str | None = None,
    stage: str = "linkgrabber",
) -> dict:
    """Move the given items into a new package named `new_name` in the given
    stage (linkgrabber | downloads)."""
    return _run(lambda: _get_client().move_to_new_package(
        new_name, package_ids, link_ids, dest, stage))


@mcp.tool()
def get_download_urls(
    package_ids: list[str] | None = None,
    link_ids: list[str] | None = None,
) -> dict:
    """Get the resolved original download URLs for the given linkgrabber items."""
    return _run(lambda: _get_client().get_download_urls(package_ids, link_ids))


# --- extensions --------------------------------------------------------------
@mcp.tool()
def list_extensions() -> dict:
    """List JDownloader extensions (id, name, installed, enabled)."""
    return _run(lambda: _get_client().list_extensions())


@mcp.tool()
def set_extension_enabled(extension_id: str, enabled: bool) -> dict:
    """Enable or disable a JDownloader extension by id (from list_extensions)."""
    return _run(lambda: _get_client().set_extension_enabled(
        extension_id, enabled))


# --- dialogs (interactive JD prompts) ----------------------------------------
@mcp.tool()
def list_dialogs() -> dict:
    """List interactive dialogs JDownloader is currently waiting on."""
    return _run(lambda: _get_client().list_dialogs())


@mcp.tool()
def get_dialog(dialog_id: str) -> dict:
    """Fetch a pending dialog's details/options."""
    return _run(lambda: _get_client().get_dialog(dialog_id))


@mcp.tool()
def answer_dialog(dialog_id: str, data: dict) -> dict:
    """Answer a pending dialog with a data payload (shape per the dialog type)."""
    return _run(lambda: _get_client().answer_dialog(dialog_id, data))


# --- basic-auth accounts (FTP / HTTP) ----------------------------------------
@mcp.tool()
def list_basic_auth() -> dict:
    """List stored FTP/HTTP basic-auth entries."""
    return _run(lambda: _get_client().list_basic_auth())


@mcp.tool()
def add_basic_auth(auth_type: str, hostmask: str, username: str,
                   password: str) -> dict:
    """Add an FTP/HTTP basic-auth entry (auth_type: FTP | HTTP). The password is
    a user-supplied credential; it travels the My.JDownloader relay
    (end-to-end encrypted) and is never stored by this server."""
    return _run(lambda: _get_client().add_basic_auth(
        auth_type, hostmask, username, password))


@mcp.tool()
def remove_basic_auth(auth_ids: list[str]) -> dict:
    """Remove FTP/HTTP basic-auth entries by id."""
    return _run(lambda: _get_client().remove_basic_auth(auth_ids))


@mcp.tool()
def set_account_credentials(account_id: str, username: str,
                            password: str) -> dict:
    """Update a hoster account's username/password. The password is a
    user-supplied credential; it travels the My.JDownloader relay (end-to-end
    encrypted) and is never stored by this server."""
    return _run(lambda: _get_client().set_account_credentials(
        account_id, username, password))


@mcp.tool()
def get_premium_hoster_url(hoster: str) -> dict:
    """Get the signup/premium URL for a hoster."""
    return _run(lambda: _get_client().get_premium_hoster_url(hoster))


# --- yt-dlp backend (bypass JD's blocked hosts) ------------------------------
@mcp.tool()
def ytdlp_download(url: str, dest: str | None = None, audio_only: bool = False,
                   cookies_from_browser: str | None = None,
                   cookies_file: str | None = None) -> dict:
    """Download a URL directly via yt-dlp (thousands of video/social sites) —
    bypasses JDownloader entirely. Use when JD reports a host blocked or
    'plugin outdated' (e.g. TikTok/YouTube). For private/login-gated content
    (your own TikTok videos, members-only posts) authenticate with either
    cookies_from_browser (chrome|firefox|edge|brave|... — browser must be CLOSED
    on Windows) or cookies_file (a Netscape cookies.txt path — works while the
    browser is open). Returns the saved file path."""
    return _run(lambda: _ytdlp_download(url, dest, audio_only,
                                        cookies_from_browser, cookies_file))


@mcp.tool()
def smart_download(url: str, dest: str | None = None, audio_only: bool = False,
                   backend: str | None = None,
                   cookies_from_browser: str | None = None,
                   cookies_file: str | None = None,
                   jd_wait_s: int = 45) -> dict:
    """Download a URL, whatever it takes. Known video/social sites (tiktok,
    youtube, x, instagram, reddit, ...) go straight to yt-dlp. Everything else is
    tried on JDownloader FIRST and, if JD's link breaks within jd_wait_s
    (offline / error / plugin-outdated / stalled), AUTO-FALLS-BACK to yt-dlp.
    Force one engine with backend='ytdlp' or 'jd' (strict, no fallback).
    cookies_from_browser / cookies_file unlock private content on the yt-dlp path."""
    def run():
        if backend == "ytdlp" or (backend is None and is_video_host(url)):
            return {"routed_to": "ytdlp",
                    **_ytdlp_download(url, dest, audio_only,
                                      cookies_from_browser, cookies_file)}
        if backend == "jd":
            return {"routed_to": "jd", **_get_client().download([url], dest)}
        # auto + non-video host: try JD, fall back to yt-dlp when it breaks.
        c = _get_client()
        jd = c.add_and_track(url, dest, jd_wait_s)
        if jd["outcome"] in ("downloading", "finished"):
            return {"routed_to": "jd", **jd}
        c.remove_tracked(jd["marker"])          # clear the failed JD entry
        return {"routed_to": "jd->ytdlp", "jd_outcome": jd["outcome"],
                "jd_reason": jd.get("reason"),
                **_ytdlp_download(url, dest, audio_only,
                                  cookies_from_browser, cookies_file)}
    return _run(run)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
