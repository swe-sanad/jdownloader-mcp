"""FastMCP server exposing the JDownloader download lifecycle as tools.

Thin glue only: every tool delegates to a single JDClient (built lazily from
env) and is guarded so a myjdapi error becomes a clean {"ok": False, "error"}
instead of a traceback. See docs/ for the lifecycle model and API reference.
"""
from __future__ import annotations

import os
from typing import Any, Callable

import requests
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

from .client import JDClient, JDError
from myjdapi import MYJDException

load_dotenv()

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
        email = os.environ.get("MYJD_EMAIL")
        password = os.environ.get("MYJD_PASSWORD")
        device = os.environ.get("MYJD_DEVICE")
        missing = [k for k, v in
                   {"MYJD_EMAIL": email, "MYJD_PASSWORD": password,
                    "MYJD_DEVICE": device}.items() if not v]
        if missing:
            raise JDError(
                "Missing env var(s): " + ", ".join(missing)
                + ". Set them (e.g. in .env) to your My.JDownloader login and "
                "the JDownloader device name."
            )
        _client = JDClient(email, password, device)
    return _client


def _run(fn: Callable[[], Any]) -> Any:
    """Execute a client call, converting known failures into a clean error dict."""
    try:
        return {"ok": True, "result": fn()}
    except (JDError, MYJDException, requests.exceptions.RequestException) as exc:
        # RequestException catches myjdapi's unguarded GET path (lazy connect,
        # raw_action GET) so even a relay/network failure returns a clean dict.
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
    """Overall download-controller state and aggregate speed (bytes/s)."""
    return _run(lambda: _get_client().status())


@mcp.tool()
def wait_for(package_id: str, timeout_s: int = 60) -> dict:
    """Bounded poll of one download package (cap 120s). Returns finished/failed/
    still_running/not_found — re-call on still_running."""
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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
