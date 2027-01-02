# Contracts

The HTTP API, the interfaces between modules and the browser engine. The browser and the server must agree on all of it.

All `/api/` calls need the login cookie. Every non-GET call also needs `X-Photo-Ingest: 1`. Errors are `{"error": "..."}` with a 4xx/5xx status. Folder paths in the API and the database are relative to the library root, with `/` separators (`Photos/2026/2026-12-26/DSA05161.ARW`). Times are camera-local `YYYY-MM-DDTHH:MM:SS`. Sizes are bytes, `mtime_ms` is a Unix time in milliseconds.

## Content ID

`sha256( sha256(chunk_0) || sha256(chunk_1) || ... )` as lowercase hex, joining the raw 32-byte digests. Chunks are 16 MiB (`config.CHUNK_SIZE`), the last one shorter. An empty file has zero chunks. Browser and server must agree; test vectors:

| Content | Content ID |
|---|---|
| empty | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| `abc` | `4f8b42c22dd3729b519ba6f68d2da7cc5b2d606d05daed5ad5128cc03e6c6358` |
| 16 MiB + 1 zero bytes | `9463cfd27faaf44cdf117dd645b6e53aecad93c7d54d779112fdc67c990f5197` |

## Python interfaces

```python
# media.py: no Flask, no database
read_info(header: bytes, name: str, size: int, tz: str) -> MediaInfo   # header = first 256 KiB; sidecar XML is complete
read_info_file(path: Path, tz: str, name: str | None = None) -> MediaInfo   # complete file; never uses mtime
# Neither raises on bad content. date_source is EXIF, SIDECAR or MP4; None when no date was found.
# The caller applies the mtime fallback, pairs C0005M01.XML with C0005.MP4, and holds unbelievable dates.

# store.py: no Flask, no database
class StoreError(Exception)          # message is safe to show the user
class DestExists(StoreError)
class NoSpace(StoreError)
content_id_of(path: Path) -> str
safe_name(name: str) -> str          # basename; raises StoreError on empty, dot-names, separators, control characters
write_chunk(root: Path, upload_id: str, index: int, data: bytes, sha256: str) -> None   # index 0 truncates and restarts
verify(root: Path, upload_id: str, content_id: str, size: int) -> Path                  # fsync, re-read, compare; returns the .part
publish(part: Path, dest: Path, root: Path, mtime_ms: int) -> None                      # link + unlink; raises DestExists
discard(root: Path, upload_id: str) -> None                                             # own .part only
check_space(root: Path, incoming: int, min_free: int) -> None                           # raises NoSpace
clean_stale(root: Path, max_age_days: int = 7) -> int                                   # own .part files only

# profiles.py
bp                                                   # routes below
seed(cfg: Config) -> None                            # only when never seeded before; no-op if seed_name is empty
resolve_folder(library: Path, rel: str) -> Path      # realpath inside library, else ValueError
get(conn, profile_id: int) -> sqlite3.Row | None

# sessions.py
bp                                                   # routes below
startup(cfg: Config) -> None                         # calls store.clean_stale for each profile root
```

`upload_id` is `<session id>-<file id>`, matching `[0-9a-f]{32}-[0-9]+`. A part file is `<profile root>/.photo-ingest/<upload_id>.part`.

## Profiles and folders

| Call | Body | Answer |
|---|---|---|
| `GET /api/profiles` | | `{"profiles": [{"id", "name", "folder", "missing", "warning"}]}`; `missing` is true when the folder is gone |
| `POST /api/profiles` | `{"name", "folder"}` | 201, the profile |
| `PATCH /api/profiles/<id>` | `{"name"?, "folder"?}` | the profile |
| `DELETE /api/profiles/<id>` | | 204; database rows only |
| `GET /api/folders?path=Photos` | | `{"path", "parent", "folders": [{"name", "path"}]}`; hides dot-folders; `parent` is null at the root |
| `POST /api/folders` | `{"path"}` | 201, `{"path"}`; creates one level |

Refused with 400: a path outside the library, the library root itself, anything in or under a folder named `immich_uploads` or `.photo-ingest`. Refused with 409: a name or folder already in use. `warning` is text for a folder in or under `jpgs`, else null.

## Import sessions

Order: create → headers → plan → hashes (if asked) → plan → dates (if held) → selection → chunks and finish per file → report.

### `POST /api/sessions`
`{"profile_id": 1, "files": [{"path": "CARD/DCIM/100MSDCF/DSA05161.ARW", "size": 25231360, "mtime_ms": 1766778519000}]}`

`path` is the browser's `webkitRelativePath`. Files to ignore silently are dropped by the server. Answer 201: `{"session_id": "<32 hex>", "is_card": true, "files": [{"id": 7, "path": "...", "status": "pending"}]}`. Files with the ledger quick match come back as `already`, unknown types as `unsupported`. The browser sends headers only for `pending` files.

### `POST /api/sessions/<sid>/files/<id>/header`
Raw body: the first 256 KiB of the file, or all of it if shorter. Answer: the file object.

### `GET /api/sessions/<sid>/plan`
409 while any file is `pending`.
```json
{"session_id": "...", "is_card": true,
 "profile": {"id": 1, "name": "Alex", "folder": "Photos"},
 "need_hash": [12, 13],
 "warnings": ["84 of these files were already imported for Sam."],
 "days": [{"day": "2026-12-26", "dest": "Photos/2026/2026-12-26", "files": [FILE]}],
 "held": [{"camera_date": "1970-01-01", "files": [FILE]}],
 "unsupported": [FILE]}
```
FILE:
```json
{"id": 7, "path": "CARD/DCIM/...", "name": "DSA05161.ARW", "size": 25231360, "status": "new", "selected": true,
 "captured_at": "2026-12-26T12:48:39", "date_source": "exif", "model": "ILCE-6500",
 "orientation": 1, "preview": {"offset": 145570, "length": 722619},
 "dest": "Photos/2026/2026-12-26/DSA05161.ARW", "renamed": false, "reason": null}
```
`dest` is where the file will go or already is. `renamed` is true for a `-2` name. `preview` is null when there is none. JPGs without a preview are shown from the file itself. New files are selected by default, except those this person's last import left out; `removed` ones are not.

### `POST /api/sessions/<sid>/files/<id>/hash`
`{"content_id": "..."}`. Answer: the file object with its new status.

### `POST /api/sessions/<sid>/dates`
`{"file_ids": [3, 4], "date": "2026-12-26"}` for held files; repeating the call is fine. Both halves of a clip and its XML get the date. Answer: the plan, which can ask for new hashes.

### `POST /api/sessions/<sid>/selection`
`{"file_ids": [7, 8]}` is the full set to import; it may include `removed` files. Answer `{"files": 2, "bytes": 50364416}`. New and failed files that are not in the set are remembered as skipped for this person, and come back unselected in later sessions; those in the set are forgotten. 400 for a file in any other state, 507 when the pool is too full; neither remembers anything.

### `PUT /api/sessions/<sid>/files/<id>/chunks/<index>`
Raw body, with header `X-Chunk-SHA256: <hex>`. Chunks of one file go in order; index 0 starts the file over. Answer 204. 422 means the hash didn't match: send that chunk again. 409 means the order is wrong or the file isn't selected: restart from 0.

### `POST /api/sessions/<sid>/files/<id>/finish`
`{"content_id": "..."}`. Answer: the file object, `imported`, or `already` if the content turned out to be in the library, or `held` when the complete file (a video whose date sits at its end) has no believable date: it was not saved, and needs a date and another upload. 422 when verification fails; the part is discarded, so start again from 0. Repeating `finish` returns the same answer. Once a file is on the NAS its `selected` is false.

### `POST /api/sessions/<sid>/files/<id>/fail`
`{"reason": "card removed"}` when the browser gives up on a file. Answer: the file object. A failed file can be retried from chunk 0.

### `GET /api/sessions/<sid>`
```json
{"session_id": "...", "is_card": true, "profile": {...},
 "counts": {"imported": 80, "already": 4, "removed": 0, "held": 0, "failed": 0, "unsupported": 0, "new": 0},
 "bytes_imported": 2018508800, "safe_to_format": true, "blocking": []}
```
`blocking` lists FILE objects for everything not on the NAS. When `is_card` is false, `safe_to_format` is false.

## Browser engine

```js
import { IngestSession, contentId } from "/static/engine.js";
const s = new IngestSession({ files /* FileList or File[] */, profileId });
s.addEventListener("progress", (e) => e.detail);  // {phase: "reading"|"comparing"|"uploading", filesDone, filesTotal, bytesDone, bytesTotal, bytesPerSecond, current}
s.addEventListener("file", (e) => e.detail);      // FILE object after a status change
await s.prepare();            // create, headers, plan, hashes; resolves to the plan
await s.setDate(ids, date);   // resolves to the plan
s.fileFor(id);                // the browser File
s.previewUrl(file);           // object URL or null; caller revokes it
await s.run(selectedIds);     // uploads; resolves to the report; one failed file does not reject
s.cancel();                   // stops the call that is running; does nothing when none is
```
`prepare`, `setDate` and `run` reject with `IngestError` (`.code`: `login`, `card_removed`, `no_space`, `network`, `server`, `cancelled`; `.message` is ready to show).

`prepare`, `setDate` and `run` queue behind each other. `cancel()` acts at once, on the running one only: `prepare` and `setDate` reject with `cancelled`; `run` lets the current chunks finish (10 s at most) and resolves to the report. A request that fails for its whole retry time (about 5 minutes) stops the import with `server` or `network`.
