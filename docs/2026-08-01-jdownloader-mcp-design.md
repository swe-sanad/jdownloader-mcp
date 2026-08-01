# JDownloader MCP — Design Spec

**Date:** 2026-08-01
**Status:** Approved design, not yet built
**Owner:** Sanad

## Purpose

Give an agent (and me) **full-lifecycle** programmatic control over a
locally-running JDownloader 2 instance — add → collect → move to queue → set
priority → force-start → track → inspect download/extract directories → extract →
clean up. Targets downloads from **premium hosters, one-click hosters, link
containers (.dlc/.crypt), and captcha-gated folder links** — the one download
workload the shell can't already do.

## Scope decision (why this is small)

Only JDownloader gets an MCP. The other download workloads are already covered
by tools Claude can run directly from the shell — wrapping them would be
redundant.

| Workload | Tool | In this project? |
|---|---|---|
| Premium/OCH hosters, .dlc containers, captcha folders | **JDownloader (this MCP)** | **Yes** |
| YouTube / social video | `yt-dlp` via shell | No — works today |
| Direct URLs / bulk files | `aria2c` via shell | No — works today |
| Torrents / magnets | out of scope | No — JD doesn't do torrents |

## Architecture

A **Python FastMCP** server (~300–400 lines) that wraps
[`myjdapi`](https://github.com/mmarquezs/My.Jdownloader-API-Python-Library).
`myjdapi` already implements JDownloader's full protocol; we do not reimplement
any of it — each tool is a thin adapter over a `myjdapi` method, and `raw_action`
exposes the rest.

```
Claude ──MCP(stdio)──▶ jdownloader-mcp (FastMCP + myjdapi)
                              │
                              ▼  My.JDownloader relay (handshake/commands only)
                        JDownloader 2  (on this Windows box)
                              │
                              ▼  bytes: hoster ──direct──▶ local disk
```

- Command/control traffic goes through the My.JDownloader relay (this is the
  path `myjdapi` is built around and the reliable one).
- Actual download bytes go hoster → this machine directly; the relay is not in
  the data path.
- **JDownloader is the persistent queue and state store.** We add no DB, no
  queue, no local state of our own.

## Lifecycle model (the two lists)

Everything the agent drives flows through JD's two-stage model. Getting this
right is the whole point of the design:

```
add_links / add_container
        │
        ▼
   ┌─────────────┐   links decrypt / resolve online↔offline here
   │ LINKGRABBER │   (linkgrabber namespace)
   └─────────────┘
        │  move_to_downloads   ← the transition the agent controls
        ▼
   ┌─────────────┐   queued → downloading → finished
   │  DOWNLOADS  │   (downloads + downloadcontroller namespaces)
   └─────────────┘
        │  auto-extract if extension enabled (extension + config namespaces)
        ▼
   extracted to save dir (or a custom extraction path)
        │  remove / cleanup
        ▼
   done
```

Most lifecycle tools therefore take a `stage: "linkgrabber" | "downloads"`
argument and act on the right list, rather than duplicating into two tool sets.

## Connection

- Route: **My.JDownloader account** (email + app password), device selected by
  name.
- Credentials via **environment variables** — `MYJD_EMAIL`, `MYJD_PASSWORD`,
  `MYJD_DEVICE` — never in code, never committed. (Ecosystem norm; matches how
  the analogous `downloader-mcp` handles qBittorrent/SABnzbd creds.)
- **Fail fast:** if the env vars are missing or the device can't be reached, the
  server errors on startup / first call with a clear message rather than
  half-working.
- Pure direct-local mode (`connect_device`) is explicitly **not** used —
  `myjdapi` documents its auth as half-implemented and it's brittle.

## Tools — full lifecycle surface

Grouped by lifecycle stage. Each maps to a real `myjdapi` method (named in the
last column). `package`/`links` args accept ids from the list/query tools; most
mutating tools take `stage` to pick the list.

### Add (into the linkgrabber)
| Tool | Signature | Maps to |
|---|---|---|
| `add_links` | `(urls, package?, destination_folder?, priority?, extract_password?, download_password?, autostart=false)` | `linkgrabber.add_links` |
| `add_container` | `(type: "DLC"\|"RSDF"\|"CCF", content)` | `linkgrabber.add_container` |

### Inspect
| Tool | Signature | Maps to |
|---|---|---|
| `list_linkgrabber` | `()` → packages+links, online/offline, is_collecting | `linkgrabber.query_packages` / `query_links` / `is_collecting` |
| `list_downloads` | `()` → name, %, speed, ETA, status, host, saveTo | `downloads.query_packages` / `query_links` |
| `status` | `()` → running state, total speed, speed-limit | `downloadcontroller.get_current_state` / `get_speed_in_bytes` / `toolbar` |
| `wait_for` | `(package, timeout_s=60)` bounded poll (cap 120s), returns final state or `still_running` | polls `downloads.query_packages` |

### Transition & run
| Tool | Signature | Maps to |
|---|---|---|
| `move_to_downloads` | `(package?, links?)` — promote resolved links from linkgrabber to the queue | `linkgrabber.move_to_downloadlist` |
| `control_downloads` | `(action: "start"\|"stop"\|"pause"\|"resume")` — global queue control | `downloadcontroller.start/stop/pause_downloads` |
| `force_start` | `(package?, links?)` — bypass queue & connection limits, start now | `downloadcontroller.force_download` |
| `set_priority` | `(priority: HIGHEST\|HIGHER\|HIGH\|DEFAULT\|LOWER\|LOWEST, package?, links?, stage)` | `linkgrabber.set_priority` (downloads-list priority via `raw_action`, see note) |
| `set_enabled` | `(enabled, package?, links?, stage)` | `linkgrabber.set_enabled` / `downloads.set_enabled` |

### Directories
| Tool | Signature | Maps to |
|---|---|---|
| `get_directories` | `(package?)` → per-package `saveTo` + default download folder + effective extract dir | `downloads.query_packages.saveTo` + `config.get` (default folder & extraction path) |
| `set_download_dir` | `(directory, package)` | `downloads.set_dl_location` |
| `set_extraction` | `(enabled?, custom_path?, auto_extract?)` | `extension.setEnabled` + `config.set` on `ExtractionConfig` |

### Finish / cleanup
| Tool | Signature | Maps to |
|---|---|---|
| `remove` | `(package?, links?, stage, from_disk=false)` — from list, or list+disk | `remove_links` / `cleanup(DELETE_ALL)` |
| `reset` | `(package?, links?)` — re-download from scratch | `downloads.reset_links` |

### Escape hatch (power tool)
| Tool | Signature | Maps to |
|---|---|---|
| `raw_action` | `(namespace, method, params)` — call any JD API method not wrapped above (premium accounts, captcha, reconnect, speed-limit, downloads-list priority) | `device.action(...)` |

`raw_action` is the lazy guarantee of *completeness* — instead of wrapping all
~60 API methods, the 18 tools above cover the lifecycle and `raw_action` reaches
anything else. Trade-off: it's an unguarded passthrough, so it's documented as a
power tool, not the happy path.

**Polling is the primary pattern, not blocking.** Downloads run for minutes or
hours; a tool call must not hang. `list_downloads`/`status` are the workhorses
(agent polls), and `wait_for` is a bounded convenience only. (Lesson from
`downloader-mcp`, which is deliberately poll-only.)

### Two API caveats (grounded in the real `myjdapi` surface)
- **No Extraction namespace exists.** Extraction is the *ExtractionExtension* —
  driven via the `extension` namespace (install/enable) and `config` namespace
  (`ExtractionConfig`: custom path, auto-extract). `set_extraction` and the
  extract-dir half of `get_directories` go through those, not a dedicated module.
- **Priority on the downloads list** isn't wrapped by `myjdapi` (only
  `linkgrabber.set_priority` is). `set_priority(stage="downloads")` therefore
  routes through `raw_action` to `/downloadsV2/setPriority`.

## Error handling

- **JD not running / relay unreachable:** each tool returns a clear, actionable
  error ("JDownloader not connected — is it running and linked to
  My.JDownloader?"), never a raw stack trace.
- **Bad/expired links:** surfaced per-link in `list_downloads` status (JD marks
  them `offline`/`error`); `add_links` reports what the linkgrabber resolved vs
  rejected.
- **Captcha required:** reported as a status; the MCP does not attempt to solve
  captchas (JD's own captcha handling / a solver plugin owns that).
- **Auth failure:** distinct error telling the user to check the config
  credentials.

## Testing

- One `test_*.py` with the `myjdapi` client **mocked** — asserts each tool maps
  its inputs to the right `myjdapi` method (including `stage` routing to
  linkgrabber vs downloads, and `raw_action` passthrough) and shapes the response
  correctly. No live JD, no network in the test.
- Manual smoke check against the real local JD once, walking the whole lifecycle:
  `add_links` a known-good URL → `list_linkgrabber` shows it resolved →
  `move_to_downloads` → `force_start` → `wait_for` → `get_directories` confirms
  the save path → `remove`.

## Prerequisites (already satisfied)

- JDownloader 2 installed on this Windows machine ✔
- Linked to a My.JDownloader account ✔
- Python 3 available

## Out of scope

- Video and direct-URL downloading (shell tools already do it).
- Torrents/magnets.
- Any premium-limit "bypass" — hoster value comes from the user's own hoster
  account or a paid captcha service, not from this code.
- Dedicated wrappers for premium-account management, captcha solving, reconnect,
  and speed-limit control — reachable via `raw_action` if needed; promote to a
  first-class tool only when a real workflow demands it.
- Hosting JD on the VPS (this build targets the local Windows instance;
  a VPS variant would be a separate spec — same MCP, different device target).

## Prior art (distilled 2026-08-01)

Searched the MCP registry, Glama, and PulseMCP — **no JDownloader MCP exists.**
We build. Two adjacent download-manager MCPs were mined for patterns:

- **[`downloader-mcp`](https://github.com/CarlDog/downloader-mcp)** (qBittorrent +
  SABnzbd) — the closest structural analog: wraps a client that owns a persistent
  queue. Took: env-var creds, fail-fast on unconfigured client, poll-based
  read-only status tools (no blocking waits). This is why our surface is
  poll-first.
- **[`media-downloader`](https://github.com/Knuckles-Team/media-downloader)**
  (yt-dlp style) — took nothing structural; rejected its condensed/verbose tool
  modes (we have 4 tools) and its progress-callback system (MCP can't cleanly
  stream mid-call). Noted its prompt-injection-defense stance — low risk for us
  since URLs come from the user in chat, not from scraped content.

Building block we reuse instead of reinventing:
[`myjdapi`](https://github.com/mmarquezs/My.Jdownloader-API-Python-Library) — the
JD protocol client. We add a lifecycle-shaped MCP layer on top, nothing more.

## Registering the MCP

Once built, add to Claude Code via `claude mcp add` (stdio server pointing at
the Python entrypoint), or the equivalent `.mcp.json` / settings entry.
```
