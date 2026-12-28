# photo-ingest — agent notes

Web app that imports SD cards from the browser into one `YYYY/YYYY-MM-DD` tree per person on the NAS. **Public repo** — deployment details go in the gitignored `CLAUDE.local.md`. Rules and duplicate handling: `docs/design.md`. HTTP and module contracts: `docs/api.md`.

## Commands

The gate (before every commit):

```
uv run python -m compileall -q photo_ingest
uv run python -m unittest
node --test "tests/js/**/*.test.js"
node tests/browser/run.mjs              # engine in headless Chrome, fake server
node tests/browser/ui.mjs               # whole flow in headless Chrome, real server
```

Dev server: `mkdir -p .dev/library .dev/state && PHOTO_INGEST_LIBRARY=.dev/library PHOTO_INGEST_STATE=.dev/state PHOTO_INGEST_PASSWORD=devdevdev PORT=8099 uv run photo-ingest`, then `http://localhost:8099` (localhost counts as a secure context, so `crypto.subtle` works).

## Layout

- `models.py` statuses and `MediaInfo` · `db.py` schema · `web.py` `cfg()` and per-request `conn()` · `auth.py` login, host check, CSRF header.
- `media.py` dates and previews · `store.py` chunks, verify, publish · `plan.py` + `sessions.py` duplicates and import API · `profiles.py` people and folders · `pages.py` + `templates/` + `static/` UI.
- `tests/__init__.py` has `temp_config` and `client_for`.

## Invariants

- **Never overwrite or delete a library file.** Only the app's own `.photo-ingest/*.part` files are ever deleted.
- **Published means verified:** write the part, fsync, re-read, compare with the browser's content ID, then `os.link` to the final name and unlink the part. Never `rename`/`replace`, which overwrite. Keep the source mtime.
- The folder is the camera's local capture date, zero-padded, with no timezone conversion for EXIF. The server decides it from the complete file.
- One content ID definition (`docs/api.md`) in Python and JS, held together by the shared test vectors.
- "Safe to format" only when the whole card was chosen and every file on it is `already` or `imported`. Anything else is listed as blocking. When unsure, it is not safe.
- Browser-supplied names and paths are untrusted: only `store.safe_name` output reaches the filesystem, and folders go through `profiles.resolve_folder`.
- The card is never written to.

## Settled decisions

- JPGs go beside the RAWs.
- Feeding Immich is an intended use: one external library per person over their folder, mounted read-only. No Immich API calls. `immich_uploads` is refused because Immich ignores files it didn't put there; `jpgs` only gives a reminder.
- No card deletion, no renaming beyond the `-2` conflict suffix, no event names on folders.
- One shared password, home network only.
- No sub-file resume across page reloads: the ledger skips finished files, a half-sent file starts over.
- Images are built locally; no registry.

## Traps

- **Same size does not mean same photo.** Compressed ARWs from one shoot often have identical sizes. So `Ledger.may_hold` wants the capture second to match too before a file is read for comparison; a miss only costs an upload, because publishing checks content again.
- On ZFS, `POSIX_FADV_DONTNEED` does not empty the cache, so the re-read may come from memory. It still catches errors in transfer and in our own writing; ZFS checksums cover the disk.
- `crypto.subtle` exists only on HTTPS or localhost and has no streaming API.
- Day folders can carry a suffix (`2018-02-25_Birthday`). Look for duplicates in `YYYY-MM-DD*`; write only to the plain name.
- Two card files can share name, size and time (`100MSDCF`, `101MSDCF`). A quick match counts only if no other file of the session matches the same ledger row (`Ledger.sole_matches`), always judged over the whole session.
- Files get culled and edited after import, so the ledger's content ID, not the current file, says what was imported.

## Review focus

- Any path that could overwrite, delete or misplace a library file, or show "safe to format" wrongly.
- Two uploads racing for one name. Path traversal. Personal photos in tests or commits.
