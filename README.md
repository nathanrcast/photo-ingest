# photo-ingest

Import photos and videos from an SD card to your NAS, from the browser of whatever computer has the card reader. Each person gets their own folder, filled as `YYYY/YYYY-MM-DD/` by the camera's capture date. When everything on the card is verified on the NAS, the page says it is safe to format.

- **Nothing to install on the computer, and the card doesn't go in the NAS.** Open the page, choose the person, choose the card. The container needs no privileges or access to devices.
- **Verified:** the browser hashes each file, the server writes it, reads it back and compares before the file gets its final name.
- **Knows what it already has:** past imports are recognised by content, also after you rename a day folder or edit a file. Importing a card twice uploads nothing.
- **Never** writes to the card, and never overwrites or deletes a library file.

It only files photos. There is no gallery, editing or automatic import when a card is inserted.

## Run it

You need Docker with Compose and a proxy that serves HTTPS: browsers offer the hashing only over HTTPS or on `localhost`.

```sh
git clone https://github.com/nathanrcast/photo-ingest.git && cd photo-ingest
docker build -t photo-ingest:live .
cat > .env <<'ENV'
PHOTO_INGEST_PASSWORD=choose-a-long-one
PHOTO_INGEST_HOSTS=photos.example.com,localhost,127.0.0.1
PHOTO_INGEST_TZ=Europe/London
LIBRARY_PATH=/path/to/photos
STATE_PATH=/path/to/state
PUID=1000
PGID=1000
ENV
docker compose up -d
```

Both folders must exist and be writable by `PUID`. `STATE_PATH` holds a small SQLite database; keep it outside the library.

| Variable | Meaning |
|---|---|
| `PHOTO_INGEST_PASSWORD` | required, at least 8 characters, shared by everyone |
| `PHOTO_INGEST_HOSTS` | comma-separated host names the app answers to; keep `127.0.0.1`, the health check uses it |
| `PHOTO_INGEST_TZ` | time zone for videos and files without a capture date, default `UTC`; a wrong one can file them under the neighbouring day |
| `PHOTO_INGEST_SEED_NAME`, `PHOTO_INGEST_SEED_FOLDER` | optional first person, created once; the folder is relative to the library |
| `PUID`, `PGID`, `EXTRA_GID` | user, group and one additional group the container runs as, default 1000 |
| `HTTP_PORT` | port on the host, default 8080 |

The proxy must allow 17 MB request bodies and wait long enough for a large video to be verified. For nginx:

```nginx
client_max_body_size 32m;
proxy_read_timeout 1200s;
proxy_request_buffering off;
```

Changing the password: edit `.env`, delete `secret.key` in the state folder and recreate the container, which signs everyone out.

## Good to know

- Made for a home network. There is one shared password and no limit on login attempts, so don't expose it to the internet.
- Used with Sony cameras (ARW, JPG, MP4) and tested in Chrome. Other formats are accepted: NEF, CR2, CR3, DNG, ORF, RW2, RAF, HEIC, MOV, MTS. CR3, RAF, HEIC and MTS have no date reader yet, so they are filed by the file's modification time.
- Hard links must work inside the library: each file is published with one. Most local file systems have them; exFAT and some network mounts don't.
- An import is refused if it would leave less than 50 GB free.
- A folder named `immich_uploads` can't be used, and one named `jpgs` gives a warning, to keep imports out of an Immich library.
- "Safe to format" means one verified copy on the NAS. It is not a backup.

How it decides dates, duplicates and "safe": `docs/design.md`. HTTP and module contracts: `docs/api.md`. Development: `AGENTS.md`.

## License

MIT
