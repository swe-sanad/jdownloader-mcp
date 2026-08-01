"""Live end-to-end smoke test against a real, running JDownloader 2.

Walks the whole lifecycle with a tiny file, then cleans up (removes from disk).
Reads My.JDownloader creds from env / .env. If they're absent it SKIPS (exit 0)
so it's safe to run anywhere.

    uv run python smoke_test.py            # or: .venv/Scripts/python smoke_test.py

Env:
    MYJD_EMAIL, MYJD_PASSWORD, MYJD_DEVICE   (required to actually run)
    TEST_URL   small direct download (default: a small GitHub raw file)
    TEST_DIR   where to save it (default: a temp dir; removed after)
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

from dotenv import load_dotenv

from jdownloader_mcp.client import JDClient, JDError

TEST_URL = os.environ.get(
    "TEST_URL",
    "https://raw.githubusercontent.com/mmarquezs/"
    "My.Jdownloader-API-Python-Library/master/README.md",
)


def _find_package(packages, name_hint):
    for p in packages:
        if name_hint.lower() in str(p.get("name", "")).lower():
            return p
    return packages[0] if packages else None


def main() -> int:
    load_dotenv()
    if not all(os.environ.get(k) for k in
               ("MYJD_EMAIL", "MYJD_PASSWORD", "MYJD_DEVICE")):
        print("SKIP: set MYJD_EMAIL / MYJD_PASSWORD / MYJD_DEVICE to run the "
              "live smoke test.")
        return 0

    dest = os.environ.get("TEST_DIR") or tempfile.mkdtemp(prefix="jdmcp-smoke-")
    client = JDClient(
        os.environ["MYJD_EMAIL"], os.environ["MYJD_PASSWORD"],
        os.environ["MYJD_DEVICE"],
    )

    print("1/7 connecting…")
    client.connect()
    print("    connected. state:", client.status())

    print(f"2/7 add_links -> {TEST_URL}")
    client.add_links([TEST_URL], package="jdmcp-smoke",
                     destination_folder=dest, autostart=False)

    print("3/7 waiting for linkgrabber to resolve…")
    pkg = None
    for _ in range(30):
        lg = client.list_linkgrabber()
        pkg = _find_package(lg["packages"], "jdmcp-smoke")
        if pkg and not lg["collecting"]:
            break
        time.sleep(1)
    assert pkg, "link never resolved in the linkgrabber"
    print("    resolved package uuid:", pkg.get("uuid"))

    print("4/7 move_to_downloads")
    client.move_to_downloads(package_ids=[pkg["uuid"]])

    print("5/7 find in download queue + force_start")
    dl = None
    for _ in range(30):
        dl = _find_package(client.list_downloads()["packages"], "jdmcp-smoke")
        if dl:
            break
        time.sleep(1)
    assert dl, "package never appeared in the download queue"
    client.force_start(package_ids=[dl["uuid"]])

    print("6/7 wait_for completion")
    for _ in range(10):
        res = client.wait_for(str(dl["uuid"]), timeout_s=30)
        print("    ", res["state"])
        if res["state"] in ("finished", "failed", "stalled", "not_found"):
            break
    assert res["state"] == "finished", f"download did not finish: {res['state']}"

    dirs = client.get_directories(package_ids=[dl["uuid"]])
    save_to = dirs["packages"][0]["save_to"] if dirs["packages"] else None
    print("    saved to:", save_to)
    assert save_to, "no save path reported"

    print("7/7 cleanup (remove from disk)")
    client.remove(stage="downloads", package_ids=[dl["uuid"]], from_disk=True)

    print("\nSMOKE OK — full lifecycle verified against live JD2.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (AssertionError, JDError) as exc:
        print("SMOKE FAILED:", exc)
        sys.exit(1)
