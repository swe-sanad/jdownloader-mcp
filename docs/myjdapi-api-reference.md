# myjdapi 1.1.10 — exact API reference (introspected 2026-08-01)

Ground truth for the installed `myjdapi==1.1.10` + `mcp==1.29.0`. Build against
THIS, not upstream docs (they drift). Verified by introspecting the installed
package source.

## Connection

```python
import myjdapi
jd = myjdapi.Myjdapi()
jd.set_app_key("jdownloader-mcp")          # identify our client (optional)
jd.connect(email, password)                # raises on bad creds
jd.update_devices()                         # populate device list
device = jd.get_device(device_name=DEVICE)  # raises MYJDDeviceNotFoundException
```

- `jd.list_devices()` → `[{"name":..., "id":..., "type":"jd"}, ...]` — use to
  discover the device name if unknown.
- `device.action(path, params=(), http_action="POST")` → returns `response['data']`.
  This is the raw escape hatch; every wrapper below is sugar over it.

## Namespace attributes on `device` (EXACT names — mind the plurals)

| Attr | Class | Notes |
|---|---|---|
| `device.linkgrabber` | Linkgrabber | collecting/decrypt stage |
| `device.downloads` | Downloads | the download queue |
| `device.downloadcontroller` | DownloadController | global start/stop/pause/force |
| `device.config` | Config | advanced settings (dirs, extraction) |
| `device.extensions` | Extension | **plural** |
| `device.dialogs` | Dialog | **plural** |
| `device.accounts` | Accounts | premium hosters |
| `device.captcha` | Captcha | |
| `device.reconnect` | Reconnect | |
| `device.toolbar` | Toolbar | speed-limit toggle |
| `device.update` | Update | |
| `device.system` | System | |

## Methods actually used (exact signatures + return shape)

### Linkgrabber
- `add_links(params=[{...}])` → dict. The dict keys: `autostart`(bool),
  `links`(**str**, URLs newline- or space-separated), `packageName`(str|None),
  `extractPassword`, `priority`("DEFAULT"), `downloadPassword`,
  `destinationFolder`(str|None), `overwritePackagizerRules`(bool). **params is a
  list wrapping ONE dict.**
- `add_container(type_, content)` — type_ ∈ DLC/RSDF/CCF.
- `query_links(params=[{...}])` → `list[dict]`: `uuid`, `name`, `packageUUID`,
  `url`, `bytesTotal`, `availability` (ONLINE/OFFLINE/...), `status`, `enabled`,
  `priority`, `host`.
- `query_packages(params=[{...}])` → `list[dict]`: `uuid`, `name`, `saveTo`,
  `bytesTotal`, `childCount`, `status`, `enabled`, `priority`, `hosts`,
  `availableOnlineCount`/`availableOfflineCount`.
- `move_to_downloadlist(link_ids, package_ids)` — both `list[str]` UUIDs.
- `set_priority(priority, link_ids, package_ids)` — priority str.
- `set_enabled(enable, link_ids, package_ids)` — enable bool.
- `remove_links(link_ids=[], package_ids=[])`.
- `cleanup(action, mode, selection_type, link_ids=[], package_ids=[])`.
- `is_collecting()` → bool.

### Downloads  (⚠ NO `set_priority` here — only Linkgrabber has it)
- `query_links(params=[{...}])` → `list[dict]`: `uuid`, `name`, `packageUUID`,
  `bytesLoaded`, `bytesTotal`, `speed`, `eta`, `status`, `finished`, `running`,
  `host`, `priority`, `enabled`, `extractionStatus`.
- `query_packages(params=[{...}])` → `list[dict]`: `uuid`, `name`, `saveTo`,
  `bytesLoaded`, `bytesTotal`, `childCount`, `eta`, `speed`, `status`,
  `finished`, `running`, `enabled`, `priority`, `hosts`.
- `force_download(link_ids=[], package_ids=[])`.
- `set_dl_location(directory, package_ids=[])`  → `/downloadsV2/setDownloadDirectory`.
- `set_enabled(enable, link_ids, package_ids)`.
- `remove_links(link_ids=[], package_ids=[])`.
- `reset_links(link_ids, package_ids)`.
- `cleanup(action, mode, selection_type, link_ids=[], package_ids=[])` —
  action ∈ DELETE_ALL/DELETE_FINISHED/...; mode ∈
  REMOVE_LINKS_AND_DELETE_FILES / REMOVE_LINKS_AND_RECYCLE_FILES /
  REMOVE_LINKS_ONLY; selection_type ∈ SELECTED/UNSELECTED/ALL/NONE.
  → `from_disk=True` maps to mode=REMOVE_LINKS_AND_DELETE_FILES, selection ALL.

### DownloadController
- `start_downloads()` / `stop_downloads()` / `pause_downloads(value: bool)`.
- `force_download(link_ids, package_ids)` — **required args** (Downloads' version
  defaults them).
- `get_current_state()` → str (e.g. RUNNING / STOPPED_STATE / PAUSE).
- `get_speed_in_bytes()` → int.

### Config (directories + extraction — confirm exact keys at runtime via `list()`)
- `get(interface_name, storage, key)` / `set(interface_name, storage, key, value)`.
- `list(params=None)` → all AdvancedConfigAPIEntry rows — use this to DISCOVER
  the real interface/storage/key strings for the default download folder and the
  extraction path rather than hardcoding guesses.
- Likely targets (verify): default download dir on
  `org.jdownloader.settings.GeneralSettings` key `DefaultDownloadFolder`;
  extraction on `org.jdownloader.extensions.extraction.ExtractionConfig`.

### Extension
- `list(params=[{...}])` → `list[dict]` with `id`, `name`, `installed`,
  `enabled`. Use to find the extraction extension id.
- `isInstalled(id)` / `isEnabled(id)` / `setEnabled(id, enabled)`.

## Priority values
`HIGHEST, HIGHER, HIGH, DEFAULT, LOWER` (myjdapi docstring). JD core also accepts
`LOWEST`; pass-through and let JD validate.

## Exceptions (all importable from `myjdapi`)
`MYJDException` (base), `MYJDConnectionException` (no connection / dropped),
`MYJDDeviceNotFoundException` (bad device name), `MYJDApiException` (API-level),
`MYJDAuthFailedException` (bad creds). Catch these and return clean tool errors —
never leak a raw traceback to the model.

## FastMCP 1.29.0
```python
from mcp.server.fastmcp import FastMCP
mcp = FastMCP("jdownloader", instructions="...")
@mcp.tool()                     # sync or async fn; type hints → JSON schema
def add_links(urls: list[str], package: str | None = None) -> dict: ...
mcp.run()                       # transport="stdio" default, synchronous
```
Return dicts/lists/str; FastMCP serializes. Prefer catching myjdapi exceptions
inside each tool and returning `{"ok": False, "error": "..."}` over letting them
propagate.
