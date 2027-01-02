# Design

```
card → browser (hash, preview) → HTTPS proxy → container → .part in the library → re-read and verify → YYYY/YYYY-MM-DD/
```

The browser reads the card through its folder picker, hashes it and uploads. The server decides everything else.

## Rules

1. **Never overwrite or delete a library file.** The app deletes only its own `.part` files.
2. **Published means verified.** Write to `<person's folder>/.photo-ingest/<id>.part`, fsync, drop the page cache, re-read, compare with the browser's hash, then `os.link` to the final name and unlink the `.part`. `os.link` fails if the name exists, so it can't overwrite. The source mtime is kept.
3. **The folder is the camera's local capture date:** `YYYY/YYYY-MM-DD`, zero-padded, no time zone conversion for EXIF dates. The server decides it from the complete file, not the browser.
4. **One content ID everywhere:** SHA-256 of the joined SHA-256 digests of each 16 MiB chunk. The browser's `crypto.subtle` can't hash a stream, and this avoids loading whole videos into memory.
5. **SQLite lives outside the photo library.**
6. **"Safe to format" is strict.** It shows only if every file on the card is verified on the NAS. Failed, held, unselected, removed-since-import and unknown-type files all block it and are listed. If the chosen folder has no `DCIM/`, `PRIVATE/` or `M4ROOT/`, it never shows, because that isn't the whole card. The same goes for choosing one of those folders itself.

## Date source, in order

1. EXIF `DateTimeOriginal`
2. Sony sidecar XML (`C0005M01.XML` for `C0005.MP4`)
3. MP4 `mvhd`, converted from UTC to `PHOTO_INGEST_TZ`
4. File last-modified time, marked "inferred"

Dates before 2000 or later than tomorrow are **held** until the user enters a date for that group.

## Duplicates, per person

| Case | Action |
|---|---|
| Ledger has same name, size and mtime (±2 s), and destination still exists | Skip as verified, no hashing |
| Same content ID in ledger, destination exists | Skip, even if the NAS copy was edited later |
| Same content ID in ledger, destination gone (you culled it) | Skip as "removed since import"; checkbox to import again |
| Destination gone, but the same content is in another `YYYY-MM-DD*` folder of that day (you renamed it) | Skip as verified, ledger updated |
| Ledger destination outside the profile's present folder (you changed it) | Ignore the ledger entry |
| Several files on the card look like one past import (name, size, mtime) | Hash them all |
| Not in ledger, same name in any `YYYY-MM-DD*` folder for that day | Hash both. Equal: skip and add to ledger. Different: name conflict |
| Name conflict, different content | Import as `DSC01234-2.ARW`; same suffix on its new JPG/XML partners |
| Not on the NAS, and left unticked in this person's last import (same last folder, name, size and mtime) | List it unticked as "skipped before"; still blocks "safe to format". Importing it forgets the skip |
| Already imported to **another** profile | Warn before import (probably the wrong person selected) |

The `YYYY-MM-DD*` match covers folders like `2018-02-25_Birthday`. New files always go to the plain-date folder.

## File types

- **Imported:** ARW, NEF, CR2, CR3, DNG, ORF, RW2, RAF, JPG/JPEG, HEIC, MP4, MOV, MTS, AVI, and clip XML.
- **Ignored silently:** `._*`, `.DS_Store`, camera database and thumbnail files.
- **Anything else:** listed as "not imported", which blocks "safe to format".

## Access

- One shared password, a secure session cookie, a custom header on state-changing requests, and unknown `Host` values rejected.
- The container mounts only the library and its own state folder, runs without added privileges and with a read-only root file system.
- People's folders must resolve inside the library, also through symlinks.
