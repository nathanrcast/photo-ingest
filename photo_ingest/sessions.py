"""Import sessions: manifest, plan, uploads and the report."""

import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
from collections import Counter
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

from flask import Blueprint, abort, jsonify, request
from werkzeug.exceptions import HTTPException

from photo_ingest import db, media, plan, profiles, store, web
from photo_ingest.config import CHUNK_SIZE, HEADER_SIZE, Config
from photo_ingest.models import ON_NAS, DateSource, MediaInfo, Status

bp = Blueprint("sessions", __name__)
log = logging.getLogger(__name__)

MAX_FILES = 100_000
MAX_PATH = 1024
MAX_SIZE = 2**42
MAX_MTIME = 10**13
MAX_REASON = 200
MAX_ATTEMPTS = 100
MAX_HASHES = 100_000
SESSION_DAYS = 30

UPLOADABLE = frozenset({Status.NEW, Status.REMOVED, Status.FAILED})
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(r"\d{4}-\d\d-\d\d")

# a file lock is always taken before a profile lock, and never two file locks at once
_FILE_LOCKS = [threading.Lock() for _ in range(64)]
_profile_locks: dict[int, threading.Lock] = {}
# (session, path, size, mtime_ns) -> content ID of a library file
_hashes: dict[tuple[str, str, int, int], str] = {}


class InsufficientStorage(HTTPException):
    code = 507


def startup(cfg: Config) -> None:
    conn = db.connect(cfg.db_path)
    try:
        for row in conn.execute("SELECT id, root FROM profiles").fetchall():
            try:
                root = profiles.resolve_folder(cfg.library, row["root"])
                if root.is_dir():
                    store.clean_stale(root)
            except Exception:
                log.warning("could not clean up uploads of profile %s", row["id"], exc_info=True)
        conn.execute("DELETE FROM sessions WHERE created_at < datetime('now', ?)", (f"-{SESSION_DAYS} days",))
    finally:
        conn.close()


class Ledger:
    """Past imports. Rows count for `profile_id` only while they lie under its present folder."""

    def __init__(self, conn, library: Path, profile_id: int, root: str):
        self.conn = conn
        self.library = library
        self.profile_id = profile_id
        self.prefix = f"{root}/"
        self.real = os.path.realpath(library)
        self.folders: dict[str, Path | None] = {}

    def _rows(self, where: str, *values) -> list:
        return self.conn.execute(f"SELECT * FROM ledger WHERE {where} ORDER BY id", values).fetchall()

    def quick(self, name: str, size: int, mtime_ms: int) -> list:
        """Rows of every profile that look like this file."""
        return [r for r in self._rows("name = ? AND size = ?", name, size)
                if plan.quick_match(mtime_ms, r["mtime_ms"])]

    def content(self, content_id: str, size: int) -> list:
        return self._rows("content_id = ? AND size = ?", content_id, size)

    def own(self, rows) -> list:
        return [r for r in rows if r["profile_id"] == self.profile_id and r["dest"].startswith(self.prefix)]

    def may_hold(self, size: int, dated: plan.Dated) -> bool:
        """Whether a past import could have this content. RAW files share sizes, so a camera date must match too."""
        second = dated.captured_at[:19] if dated.source == DateSource.EXIF and not dated.held else None
        return self.conn.execute(
            "SELECT 1 FROM ledger WHERE profile_id = ? AND size = ? AND substr(dest, 1, ?) = ?"
            " AND (? IS NULL OR captured_at IS NULL OR substr(captured_at, 1, 19) = ?) LIMIT 1",
            (self.profile_id, size, len(self.prefix), self.prefix, second, second)).fetchone() is not None

    def sole_matches(self, files) -> dict[int, tuple[Status, object]]:
        """Quick matches of (key, name, size, mtime_ms), without the rows that several files look like.

        `files` must be the whole session: only one of the lookalikes can be the file that was imported.
        """
        candidates = {key: self.own(self.quick(name, size, mtime_ms)) for key, name, size, mtime_ms in files}
        claims = Counter(row["id"] for rows in candidates.values() for row in rows)
        found = {key: self.match(rows) for key, rows in candidates.items()}
        return {key: match for key, match in found.items() if match and claims[match[1]["id"]] == 1}

    def _path(self, dest: str) -> Path | None:
        parent, name = plan.split_path(dest)
        if parent not in self.folders:
            try:
                self.folders[parent] = profiles.resolve_folder(self.library, parent)
            except (OSError, ValueError):
                self.folders[parent] = None
        folder = self.folders[parent]
        return folder / name if folder else None

    def on_nas(self, dest: str | None, content_id: str | None) -> bool:
        if not dest or content_id is None or not dest.startswith(self.prefix):
            return False
        # a different file published under this name later means the recorded one is gone
        latest = self.conn.execute("SELECT content_id FROM ledger WHERE dest = ? ORDER BY id DESC LIMIT 1",
                                   (dest,)).fetchone()
        if latest is None or latest["content_id"] != content_id:
            return False
        path = self._path(dest)
        return path is not None and _is_file(path)

    def match(self, rows) -> tuple[Status, object] | None:
        return plan.match_ledger(rows, lambda r: self.on_nas(r["dest"], r["content_id"]))

    def relative(self, path: Path) -> str:
        return path.relative_to(self.real).as_posix()

    def add(self, content_id: str, f, captured_at: str, dest: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO ledger(profile_id, content_id, name, size, mtime_ms, captured_at, dest)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.profile_id, content_id, f["name"], f["size"], f["mtime_ms"], captured_at, dest))


def _is_file(path: Path) -> bool:
    """An emptied file does not count: nothing empty is ever imported."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _entries(folder: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(folder) as entries:
            return list(entries)
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        abort(503, "the library can't be read")


class Library:
    """Day folders of one profile, each listed once."""

    def __init__(self, root: Path):
        self.root = root
        self.years: dict[str, list[os.DirEntry]] = {}
        self.days: dict[str, dict[str, list[Path]]] = {}

    def plain(self, day: str) -> Path:
        return self.root / day[:4] / day

    def taken(self, day: str) -> set[str]:
        return {e.name.casefold() for e in _entries(self.plain(day))}

    def _index(self, day: str) -> dict[str, list[Path]]:
        if day not in self.days:
            year = day[:4]
            if year not in self.years:
                self.years[year] = [e for e in _entries(self.root / year) if e.is_dir(follow_symlinks=False)]
            index: dict[str, list[Path]] = {}
            folders = [self.plain(day)]
            folders += [Path(e.path) for e in self.years[year]
                        if e.name != day and plan.is_day_folder(e.name, day)]
            for folder in folders:
                for entry in _entries(folder):
                    if entry.is_file(follow_symlinks=False):
                        for key in plan.lookup_keys(entry.name):
                            index.setdefault(key, []).append(Path(entry.path))
            self.days[day] = index
        return self.days[day]

    def candidates(self, day: str, name: str, size: int) -> list[tuple[Path, os.stat_result]]:
        found = []
        for path in self._index(day).get(name.casefold(), ()):
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size == size:
                found.append((path, info))
        return found

    def same_content(self, sid: str, day: str, name: str, size: int, content_id: str) -> Path | None:
        for path, info in self.candidates(day, name, size):
            key = sid, str(path), info.st_size, info.st_mtime_ns
            found = _hashes.get(key)
            if found is None:
                try:
                    found = store.content_id_of(path)
                except store.StoreError:
                    continue
                if len(_hashes) >= MAX_HASHES:
                    _hashes.clear()
                _hashes[key] = found
            if found == content_id:
                return path
        return None


def _info(f) -> MediaInfo | None:
    if not f["info"]:
        return None
    data = json.loads(f["info"])
    source = data.get("date_source")
    return MediaInfo(**{**data, "date_source": DateSource(source) if source else None})


def _facts(f) -> plan.Facts:
    info = _info(f)
    if f["status"] in ON_NAS | {Status.REMOVED} and f["captured_at"]:
        info = MediaInfo(captured_at=f["captured_at"])
    return plan.Facts(f["id"], plan.split_path(f["path"])[0], f["name"], f["mtime_ms"], info, f["manual_date"])


def _file_json(f, status: str | None = None, reason: str | None = None) -> dict:
    info = _info(f) or MediaInfo()
    preview = None
    if info.preview_offset is not None:
        preview = {"offset": info.preview_offset, "length": info.preview_length}
    dest = f["dest"]
    return {"id": f["id"], "path": f["path"], "name": f["name"], "size": f["size"],
            "status": status or f["status"], "selected": bool(f["selected"]), "captured_at": f["captured_at"],
            "date_source": f["date_source"], "model": info.model, "orientation": info.orientation,
            "preview": preview, "dest": dest,
            "renamed": bool(dest) and plan.split_path(dest)[1].casefold() != f["name"].casefold(),
            "reason": reason or f["reason"]}


def _update(conn, file_id: int, **values) -> None:
    columns = ", ".join(f"{name} = ?" for name in values)
    conn.execute(f"UPDATE session_files SET {columns} WHERE id = ?", (*values.values(), file_id))


def _skip_key(profile_id: int, f) -> tuple:
    """Only the last folder counts: the card's label and the level it was chosen at can change."""
    return profile_id, "/".join(f["path"].split("/")[-2:]), f["size"], f["mtime_ms"]


_SKIP_MATCH = f"profile_id = ? AND path = ? AND size = ? AND abs(mtime_ms - ?) <= {plan.QUICK_MTIME_MS}"


def _preselected(conn, profile_id: int, f, status: str) -> bool:
    """New files are selected unless the last import for this person left them out."""
    return status == Status.NEW and conn.execute(
        f"SELECT 1 FROM skipped WHERE {_SKIP_MATCH}", _skip_key(profile_id, f)).fetchone() is None


def _files(conn, sid: str) -> list:
    return conn.execute("SELECT * FROM session_files WHERE session_id = ? ORDER BY id", (sid,)).fetchall()


def _folder_files(conn, sid: str, folder: str) -> list:
    """The session's files directly in one card folder."""
    prefix = f"{folder}/" if folder else ""
    rows = conn.execute("SELECT * FROM session_files WHERE session_id = ? AND substr(path, 1, ?) = ? ORDER BY id",
                        (sid, len(prefix), prefix)).fetchall()
    return [r for r in rows if plan.split_path(r["path"])[0] == folder]


def _session(sid: str):
    row = None
    if _SESSION_ID.fullmatch(sid):
        row = web.conn().execute(
            "SELECT s.id, s.is_card, p.id AS profile_id, p.name, p.root FROM sessions s"
            " JOIN profiles p ON p.id = s.profile_id WHERE s.id = ?", (sid,)).fetchone()
    if row is None:
        abort(404, "no such import")
    return row


def _file(sid: str, file_id: int):
    row = None
    if file_id < 2**63:
        row = web.conn().execute("SELECT * FROM session_files WHERE id = ? AND session_id = ?",
                                 (file_id, sid)).fetchone()
    if row is None:
        abort(404, "no such file")
    return row


def _root(folder: str) -> Path:
    try:
        root = profiles.resolve_folder(web.cfg().library, folder)
    except ValueError:
        root = None
    if root is None or not root.is_dir():
        abort(503, "that person's folder is missing on the NAS")
    return root


def _file_lock(sid: str, file_id: int) -> threading.Lock:
    return _FILE_LOCKS[hash((sid, file_id)) % len(_FILE_LOCKS)]


def _upload_id(sid: str, file_id: int) -> str:
    return f"{sid}-{file_id}"


def _discard(root: Path, upload_id: str) -> None:
    try:
        store.discard(root, upload_id)
    except store.StoreError:
        log.warning("could not discard %s", upload_id, exc_info=True)


def _body() -> dict:
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        data = None
    if not isinstance(data, dict):
        abort(400, "expected a JSON object")
    return data


def _is_int(value, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _ids(data: dict) -> set[int]:
    ids = data.get("file_ids")
    if not isinstance(ids, list) or len(ids) > MAX_FILES or not all(_is_int(i, 0, 2**63 - 1) for i in ids):
        abort(400, "file_ids must be a list of file numbers")
    return set(ids)


def _content_id(data: dict) -> str:
    value = data.get("content_id")
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        abort(400, "content_id must be 64 hex digits")
    return value


def _manifest_entry(entry) -> tuple[str, int, int]:
    if not isinstance(entry, dict):
        abort(400, "each file needs a path, size and mtime_ms")
    path, size, mtime_ms = entry.get("path"), entry.get("size"), entry.get("mtime_ms")
    if not isinstance(path, str) or not 0 < len(path) <= MAX_PATH or "\0" in path \
            or any(part in ("", ".", "..") for part in path.split("/")):
        abort(400, "a file has a path that is not allowed")
    try:
        path.encode()
    except UnicodeError:
        abort(400, "a file has a path that is not allowed")
    if not _is_int(size, 0, MAX_SIZE):
        abort(400, "a file has a size that is not allowed")
    if not _is_int(mtime_ms, -MAX_MTIME, MAX_MTIME):
        abort(400, "a file has a time that is not allowed")
    return path, size, mtime_ms


@bp.post("/api/sessions")
def create():
    data = _body()
    profile_id, manifest = data.get("profile_id"), data.get("files")
    if not _is_int(profile_id, 1, 2**63 - 1):
        abort(400, "profile_id must be a number")
    if not isinstance(manifest, list) or len(manifest) > MAX_FILES:
        abort(400, f"files must be a list of at most {MAX_FILES}")
    entries = [_manifest_entry(e) for e in manifest]
    if len({path for path, _, _ in entries}) != len(entries):
        abort(400, "a file is listed twice")

    conn = web.conn()
    profile = profiles.get(conn, profile_id)
    if profile is None:
        abort(404, "no such profile")
    _root(profile["root"])

    ledger = Ledger(conn, web.cfg().library, profile_id, profile["root"])
    sid = secrets.token_hex(16)
    card = plan.is_card(path for path, _, _ in entries)
    kinds = {path: plan.classify(path, size) for path, size, _ in entries}
    found = ledger.sole_matches((path, plan.split_path(path)[1], size, mtime_ms) for path, size, mtime_ms in entries
                                if kinds[path] and kinds[path][0] == Status.PENDING)
    rows = []
    for path, size, mtime_ms in entries:
        if kinds[path] is None:
            continue
        status, reason = kinds[path]
        name = plan.split_path(path)[1]
        captured_at = info = content_id = dest = None
        if path in found:
            status, row = found[path]
            captured_at = row["captured_at"]
            info = json.dumps(asdict(MediaInfo(captured_at=captured_at)))
            if status == Status.ALREADY:
                content_id, dest = row["content_id"], row["dest"]
        rows.append((sid, path, name, size, mtime_ms, status, captured_at, info, content_id, dest, reason))

    with db.transaction(conn):
        conn.execute("INSERT INTO sessions(id, profile_id, is_card) VALUES (?, ?, ?)", (sid, profile_id, card))
        conn.executemany(
            "INSERT INTO session_files(session_id, path, name, size, mtime_ms, status, captured_at, info,"
            " content_id, dest, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    files = [{"id": f["id"], "path": f["path"], "status": f["status"]} for f in _files(conn, sid)]
    return jsonify(session_id=sid, is_card=card, files=files), 201


@bp.post("/api/sessions/<sid>/files/<int:file_id>/header")
def header(sid: str, file_id: int):
    session = _session(sid)
    f = _file(sid, file_id)
    if f["status"] != Status.PENDING:
        return jsonify(_file_json(f))
    raw = request.get_data(cache=False)
    if len(raw) != min(f["size"], HEADER_SIZE):
        abort(400, "expected the start of the file")
    tz = web.cfg().timezone
    info = media.read_info(raw, f["name"], f["size"], tz)
    facts = plan.Facts(file_id, "", f["name"], f["mtime_ms"], info)
    dated = plan.resolve_dates([facts], tz, plan.today_in(tz))[file_id]
    status = Status.HELD if dated.held else Status.NEW
    conn = web.conn()
    conn.execute(
        "UPDATE session_files SET info = ?, status = ?, selected = ?, captured_at = ?, date_source = ?"
        " WHERE id = ? AND status = ?",
        (json.dumps(asdict(info)), status, _preselected(conn, session["profile_id"], f, status),
         dated.captured_at, dated.source, file_id, Status.PENDING))
    return jsonify(_file_json(_file(sid, file_id)))


@bp.post("/api/sessions/<sid>/files/<int:file_id>/hash")
def content_hash(sid: str, file_id: int):
    session = _session(sid)
    content_id = _content_id(_body())
    conn = web.conn()
    with _file_lock(sid, file_id):
        f = _file(sid, file_id)
        if f["status"] in (Status.PENDING, Status.UNSUPPORTED):
            abort(409, "this file can't be compared now")
        if f["status"] in (Status.IMPORTED, Status.FAILED):
            return jsonify(_file_json(f))
        root = _root(session["root"])
        ledger = _ledger(session)
        library = Library(root)
        tz = web.cfg().timezone
        facts = [_facts(r) for r in _folder_files(conn, sid, plan.split_path(f["path"])[0])]
        dated = plan.resolve_dates(facts, tz, plan.today_in(tz))[file_id]
        status, captured_at, dest = _by_content(session, f, content_id, dated, ledger, library)
        _update(conn, file_id, content_id=content_id, status=status, dest=dest, captured_at=captured_at,
                date_source=dated.source or f["date_source"],
                selected=f["selected"] if status == f["status"]
                else _preselected(conn, session["profile_id"], f, status))
        return jsonify(_file_json(_file(sid, file_id)))


def _ledger(session) -> Ledger:
    return Ledger(web.conn(), web.cfg().library, session["profile_id"], session["root"])


def _by_content(session, f, content_id: str, dated: plan.Dated, ledger: Ledger, library: Library):
    """(status, captured_at, dest) of a file whose content ID is known."""
    found = ledger.match(ledger.own(ledger.content(content_id, f["size"])))
    if found and found[0] == Status.ALREADY:
        return Status.ALREADY, found[1]["captured_at"], found[1]["dest"]
    # a removed file may only have moved: its day folder was renamed
    captured_at = (found and found[1]["captured_at"]) or dated.captured_at
    if found or not dated.held:
        path = library.same_content(session["id"], captured_at[:10], f["name"], f["size"], content_id)
        if path:
            dest = ledger.relative(path)
            ledger.add(content_id, f, captured_at, dest)
            return Status.ALREADY, captured_at, dest
    if found:
        return Status.REMOVED, captured_at, None
    return (Status.HELD if dated.held else Status.NEW), dated.captured_at, None


@bp.get("/api/sessions/<sid>/plan")
def get_plan(sid: str):
    return jsonify(_plan(_session(sid)))


def _plan(session) -> dict:
    conn = web.conn()
    sid, pid = session["id"], session["profile_id"]
    rows = _files(conn, sid)
    if any(f["status"] == Status.PENDING for f in rows):
        abort(409, "some files have not been read yet")
    root = _root(session["root"])
    ledger = _ledger(session)
    library = Library(root)
    tz = web.cfg().timezone

    kept = [f for f in rows if f["status"] != Status.UNSUPPORTED]
    lookalikes = ledger.sole_matches((f["id"], f["name"], f["size"], f["mtime_ms"]) for f in kept)
    matches = {}
    for f in kept:
        found = ledger.match(ledger.own(ledger.content(f["content_id"], f["size"]))) if f["content_id"] \
            else lookalikes.get(f["id"])
        if found:
            matches[f["id"]] = found
    facts = []
    for f in kept:
        fact = _facts(f)
        if f["id"] in matches:
            fact = replace(fact, info=MediaInfo(captured_at=matches[f["id"]][1]["captured_at"]))
        facts.append(fact)
    dates = plan.resolve_dates(facts, tz, plan.today_in(tz))

    state = {}  # id -> [status, captured_at, date_source, dest]
    for f in kept:
        dated = dates[f["id"]]
        status, captured_at, dest = f["status"], dated.captured_at, None
        if status == Status.IMPORTED:
            captured_at, dest = f["captured_at"], f["dest"]
        elif status == Status.FAILED:
            pass
        elif f["id"] in matches:
            status, row = matches[f["id"]]
            dest = row["dest"] if status == Status.ALREADY else None
            if status == Status.REMOVED and not f["content_id"] \
                    and library.candidates(row["captured_at"][:10], f["name"], f["size"]):
                status = Status.NEED_HASH  # perhaps its day folder was only renamed
        elif f["content_id"]:
            status, captured_at, dest = _by_content(session, f, f["content_id"], dated, ledger, library)
        elif ledger.may_hold(f["size"], dated) or (
                not dated.held and library.candidates(dated.day, f["name"], f["size"])):
            status = Status.NEED_HASH
        else:
            status = Status.HELD if dated.held else Status.NEW
        state[f["id"]] = [status, captured_at, dated.source or f["date_source"], dest]

    _name_new_files(rows, state, dates, ledger, library)

    changes = []
    for f in rows:
        if f["id"] not in state:
            continue
        status, captured_at, source, dest = state[f["id"]]
        # None leaves a selection made meanwhile alone
        selected = None if status == f["status"] else _preselected(conn, pid, f, status)
        # a quick match vouches for the recorded content, which the report checks against
        matched = matches[f["id"]][1]["content_id"] if status == Status.ALREADY and f["id"] in matches else None
        changes.append((status, selected, captured_at, source, dest, matched, f["id"], f["status"]))
    with db.transaction(conn):
        # an upload may have finished meanwhile; its result stands
        conn.executemany(
            "UPDATE session_files SET status = ?, selected = COALESCE(?, selected), captured_at = ?, date_source = ?,"
            " dest = ?, content_id = COALESCE(content_id, ?) WHERE id = ? AND status = ?", changes)

    days, held, unsupported, hashes, others = {}, {}, [], [], {}
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM profiles")}
    for f in _files(conn, sid):
        item = _file_json(f)
        if f["status"] == Status.UNSUPPORTED:
            unsupported.append(item)
            continue
        if f["status"] == Status.NEED_HASH:
            hashes.append(f["id"])
        dated = dates[f["id"]]
        if f["status"] in (Status.HELD, Status.NEED_HASH) and dated.held:
            held.setdefault(dated.day, []).append(item)
        else:
            days.setdefault((f["captured_at"] or dated.captured_at)[:10], []).append(item)
        known = ledger.quick(f["name"], f["size"], f["mtime_ms"])
        if f["content_id"]:
            known = known + ledger.content(f["content_id"], f["size"])
        for other in {r["profile_id"] for r in known} - {pid}:
            if other in names:
                others[names[other]] = others.get(names[other], 0) + 1

    return {
        "session_id": sid,
        "is_card": bool(session["is_card"]),
        "profile": _profile_json(session),
        "need_hash": hashes,
        "warnings": plan.profile_warnings(others),
        "days": [{"day": day, "dest": ledger.relative(library.plain(day)), "files": files}
                 for day, files in sorted(days.items())],
        "held": [{"camera_date": day, "files": files} for day, files in sorted(held.items())],
        "unsupported": unsupported,
    }


def _name_new_files(rows, state: dict, dates: dict, ledger: Ledger, library: Library) -> None:
    wanted, preferred = [], {}
    # new files first: the ones not selected by default must not push them to a suffix
    order = {Status.NEW: 0, Status.FAILED: 1, Status.REMOVED: 2}
    for f in rows:
        if f["id"] not in state:
            continue
        status, captured_at, _, dest = state[f["id"]]
        folder = plan.split_path(f["path"])[0]
        if status in ON_NAS and dest:
            day = captured_at[:10] if captured_at else dates[f["id"]].day
            parent, stored = plan.split_path(dest)
            number = plan.suffix_of(f["name"], stored)
            if number and parent == ledger.relative(library.plain(day)):
                preferred[folder, day, plan.stem_key(f["name"])] = number
        elif status in order and not dates[f["id"]].held:
            wanted.append((order[status], f["id"], plan.Wanted(f["id"], folder, f["name"], dates[f["id"]].day)))
    wanted = [w for _, _, w in sorted(wanted, key=lambda item: item[:2])]
    names = plan.assign_names(wanted, library.taken, preferred)
    for w in wanted:
        state[w.id][3] = ledger.relative(library.plain(w.day) / names[w.id])


def _profile_json(session) -> dict:
    return {"id": session["profile_id"], "name": session["name"], "folder": session["root"]}


@bp.post("/api/sessions/<sid>/dates")
def set_dates(sid: str):
    session = _session(sid)
    data = _body()
    ids, value = _ids(data), data.get("date")
    try:
        if not isinstance(value, str) or not _DATE.fullmatch(value):
            raise ValueError
        day = date.fromisoformat(value)
    except ValueError:
        abort(400, "date must be YYYY-MM-DD")
    if not plan.believable(day, plan.today_in(web.cfg().timezone)):
        abort(400, "the date must be between 2000 and tomorrow")
    conn = web.conn()
    files = {f["id"]: f for f in _files(conn, sid)}
    # a repeat after a lost answer finds the date already set
    if not all(i in files and (files[i]["status"] == Status.HELD or files[i]["manual_date"] == value) for i in ids):
        abort(400, "only held files can be given a date")

    def clip(f) -> tuple[str, str] | None:
        if plan.extension(f["name"]) not in plan.VIDEO_EXTENSIONS | {".xml"}:
            return None
        return plan.split_path(f["path"])[0], plan.stem_key(f["name"])

    clips = {clip(files[i]) for i in ids} - {None}
    ids |= {i for i, f in files.items() if f["status"] == Status.HELD and clip(f) in clips}
    with db.transaction(conn):
        conn.executemany("UPDATE session_files SET manual_date = ? WHERE id = ?", [(value, i) for i in ids])
    return jsonify(_plan(session))


@bp.post("/api/sessions/<sid>/selection")
def select(sid: str):
    session = _session(sid)
    ids = _ids(_body())
    conn = web.conn()
    files = {f["id"]: f for f in _files(conn, sid)}
    if not all(i in files and files[i]["status"] in UPLOADABLE for i in ids):
        abort(400, "only new, removed or failed files can be selected")
    total = sum(files[i]["size"] for i in ids)
    root = _root(session["root"])
    try:
        store.check_space(root, total, web.cfg().min_free_bytes)
    except store.NoSpace as e:
        raise InsufficientStorage(str(e)) from e
    except store.StoreError as e:
        abort(503, str(e))
    pid = session["profile_id"]
    skipped = [f for i, f in files.items() if i not in ids and f["status"] in (Status.NEW, Status.FAILED)]
    decided = [*skipped, *(files[i] for i in ids)]
    with db.transaction(conn):
        conn.execute("UPDATE session_files SET selected = 0 WHERE session_id = ?", (sid,))
        conn.executemany("UPDATE session_files SET selected = 1 WHERE id = ?", [(i,) for i in ids])
        conn.executemany(f"DELETE FROM skipped WHERE {_SKIP_MATCH}", [_skip_key(pid, f) for f in decided])
        conn.executemany("INSERT OR IGNORE INTO skipped(profile_id, path, size, mtime_ms) VALUES (?, ?, ?, ?)",
                         [_skip_key(pid, f) for f in skipped])
    return jsonify(files=len(ids), bytes=total)


def _require_uploadable(f) -> None:
    if not f["selected"] or f["status"] not in UPLOADABLE:
        abort(409, "this file is not selected for import")


@bp.put("/api/sessions/<sid>/files/<int:file_id>/chunks/<int:index>")
def chunk(sid: str, file_id: int, index: int):
    session = _session(sid)
    f = _file(sid, file_id)
    _require_uploadable(f)
    if index * CHUNK_SIZE >= f["size"]:
        abort(400, "the file has no such chunk")
    digest = request.headers.get("X-Chunk-SHA256", "")
    if not _DIGEST.fullmatch(digest):
        abort(400, "X-Chunk-SHA256 must be 64 hex digits")
    data = request.get_data(cache=False)
    if hashlib.sha256(data).hexdigest() != digest:
        abort(422, "Chunk was damaged in transfer")
    if len(data) != min(CHUNK_SIZE, f["size"] - index * CHUNK_SIZE):
        abort(400, "the chunk has the wrong length")
    with _file_lock(sid, file_id):
        _require_uploadable(_file(sid, file_id))
        root = _root(session["root"])
        try:
            store.write_chunk(root, _upload_id(sid, file_id), index, data, digest)
        except store.NoSpace as e:
            raise InsufficientStorage(str(e)) from e
        except store.StoreError as e:
            abort(409 if str(e) == "Chunk is out of order" else 503, str(e))
    return "", 204


@bp.post("/api/sessions/<sid>/files/<int:file_id>/finish")
def finish(sid: str, file_id: int):
    session = _session(sid)
    content_id = _content_id(_body())
    conn = web.conn()
    with _file_lock(sid, file_id):
        # read under the lock: a repeat of a slow finish must find the first one's answer
        f = _file(sid, file_id)
        if f["status"] in ON_NAS:
            if f["content_id"] != content_id:
                abort(409, "this file is already on the NAS with different content")
            return jsonify(_file_json(f))
        if f["status"] == Status.HELD and f["content_id"] == content_id:
            return jsonify(_file_json(f))
        _require_uploadable(f)
        try:
            _publish(session, f, content_id)
        except Exception as e:
            reason = str(e) if isinstance(e, store.StoreError) else \
                e.description if isinstance(e, HTTPException) else "the NAS could not save the file"
            _update(conn, file_id, status=Status.FAILED, reason=reason)
            if isinstance(e, store.NoSpace):
                raise InsufficientStorage(reason) from e
            if isinstance(e, HTTPException):
                raise
            log.warning("could not import file %s of %s", file_id, sid, exc_info=True)
            abort(503, reason)
        return jsonify(_file_json(_file(sid, file_id)))


def _publish(session, f, content_id: str) -> None:
    """Leaves the file imported, already or held, or raises."""
    conn = web.conn()
    sid, pid, file_id = session["id"], session["profile_id"], f["id"]
    upload_id = _upload_id(sid, file_id)
    root = _root(session["root"])
    try:
        part = store.verify(root, upload_id, content_id, f["size"])
    except store.NoSpace:
        raise
    except store.StoreError as e:
        abort(422, str(e))

    tz = web.cfg().timezone
    info = _info(f)
    complete = media.read_info_file(part, tz, f["name"])
    if complete.captured_at:
        info = replace(info or complete, captured_at=complete.captured_at, date_source=complete.date_source)
    info_json = json.dumps(asdict(info)) if info else None
    folder = plan.split_path(f["path"])[0]

    def resolve():
        mates = _folder_files(conn, sid, folder)
        facts = [replace(_facts(m), info=info) if m["id"] == file_id else _facts(m) for m in mates]
        dates = plan.resolve_dates(facts, tz, plan.today_in(tz))
        dated = dates[file_id]
        if plan.extension(f["name"]) in plan.VIDEO_EXTENSIONS and not f["manual_date"]:
            # a sidecar without a date of its own that went first: the clip joins it
            for m in mates:
                if plan.extension(m["name"]) == ".xml" and plan.stem_key(m["name"]) == plan.stem_key(f["name"]) \
                        and m["status"] in ON_NAS and not (_info(m) or MediaInfo()).captured_at:
                    dated = plan.Dated(m["captured_at"], dated.source)
        return mates, dates, dated

    # hashing library files is slow, so most of it happens before the lock
    _, _, dated = resolve()
    if not dated.held:
        Library(root).same_content(sid, dated.day, f["name"], f["size"], content_id)

    with _profile_locks.setdefault(pid, threading.Lock()):
        root = _root(session["root"])
        mates, dates, dated = resolve()
        ledger = _ledger(session)
        library = Library(root)
        status, captured_at, dest = _by_content(session, f, content_id, dated, ledger, library)
        if status == Status.REMOVED:
            # the user asked for it again
            status, captured_at, dest = Status.HELD if dated.held else Status.NEW, dated.captured_at, None

        if status == Status.NEW:
            status, target = _publish_new(f, content_id, dated, mates, dates, part, ledger, library)
            dest = ledger.relative(target)
            if status == Status.NEW:
                status = Status.IMPORTED

        result = dict(status=status, content_id=content_id, captured_at=captured_at, dest=dest,
                      date_source=dated.source or f["date_source"], info=info_json, reason=None)
        if status == Status.HELD:
            result.update(selected=0, reason="the date in the file is not believable")
        if status in ON_NAS:
            result.update(selected=0)
            with db.transaction(conn):
                ledger.add(content_id, f, captured_at, dest)
                _update(conn, file_id, **result)
        else:
            _update(conn, file_id, **result)
        if status != Status.IMPORTED:
            _discard(root, upload_id)


def _publish_new(f, content_id: str, dated: plan.Dated, mates: list, dates: dict, part: Path, ledger: Ledger,
                 library: Library) -> tuple[Status, Path]:
    """(NEW, the published file), or (ALREADY, a file of that name with this content)."""
    target_folder = library.plain(dated.day)
    parent = ledger.relative(target_folder)
    stem = plan.stem_key(f["name"])
    partners, pending, planned = [], [], []
    for m in mates:
        if m["id"] == f["id"] or plan.stem_key(m["name"]) != stem:
            continue
        stored_in, stored = plan.split_path(m["dest"] or "")
        if m["status"] in ON_NAS:
            if stored_in == parent and plan.suffix_of(m["name"], stored):
                partners.append(plan.suffix_of(m["name"], stored))
        elif m["selected"] and m["status"] in UPLOADABLE and dates[m["id"]].day == dated.day \
                and m["name"].casefold() != f["name"].casefold():
            pending.append(m["name"])
    stored_in, stored = plan.split_path(f["dest"] or "")
    if stored_in == parent and plan.suffix_of(f["name"], stored):
        planned.append(plan.suffix_of(f["name"], stored))

    taken = library.taken(dated.day)
    for _ in range(MAX_ATTEMPTS):
        number = next((n for n in partners if plan.suffixed(f["name"], n).casefold() not in taken), None)
        if number is None:
            number = plan.choose_suffix([f["name"], *pending], taken, planned)
        target = target_folder / plan.suffixed(f["name"], number)
        try:
            store.publish(part, target, library.root, max(0, f["mtime_ms"]))
            return Status.NEW, target
        except store.DestExists:
            if _is_file(target) and target.stat().st_size == f["size"] and store.content_id_of(target) == content_id:
                return Status.ALREADY, target
            taken |= library.taken(dated.day) | {target.name.casefold()}
    raise store.StoreError("Could not find a free name for the file")


@bp.post("/api/sessions/<sid>/files/<int:file_id>/fail")
def fail(sid: str, file_id: int):
    session = _session(sid)
    reason = _body().get("reason")
    if not isinstance(reason, str):
        abort(400, "reason must be a string")
    reason = "".join(c for c in reason[:MAX_REASON] if c.isprintable()) or "the upload failed"
    with _file_lock(sid, file_id):
        f = _file(sid, file_id)
        if f["status"] not in ON_NAS | {Status.UNSUPPORTED}:
            _update(web.conn(), file_id, status=Status.FAILED, reason=reason)
            try:
                root = _root(session["root"])
            except HTTPException:
                pass  # nothing to discard in a folder that is not there
            else:
                _discard(root, _upload_id(sid, file_id))
        return jsonify(_file_json(_file(sid, file_id)))


@bp.get("/api/sessions/<sid>")
def report(sid: str):
    session = _session(sid)
    conn = web.conn()
    ledger = _ledger(session)
    counts = dict.fromkeys(("imported", "already", "removed", "held", "failed", "unsupported", "new"), 0)
    blocking, imported_bytes, total = [], 0, 0
    for f in _files(conn, sid):
        total += 1
        status, reason = f["status"], None
        if status in ON_NAS and not ledger.on_nas(f["dest"], f["content_id"]):
            status, reason = Status.REMOVED, "no longer on the NAS"
        counts[status if status in counts else "new"] += 1
        if status == Status.IMPORTED:
            imported_bytes += f["size"]
        if status not in ON_NAS:
            blocking.append(_file_json(f, status, reason))
    safe = bool(session["is_card"]) and total > 0 and not blocking
    return jsonify(session_id=sid, is_card=bool(session["is_card"]), profile=_profile_json(session),
                   counts=counts, bytes_imported=imported_bytes, safe_to_format=safe, blocking=blocking)
