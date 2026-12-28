import logging
import os
import re
import sqlite3
import unicodedata
from pathlib import Path

from flask import Blueprint, abort, jsonify, request

from photo_ingest import db, web
from photo_ingest.config import PART_DIR, Config

bp = Blueprint("profiles", __name__)
log = logging.getLogger(__name__)

REFUSED = {"immich_uploads", PART_DIR}
IMMICH_DIR = "jpgs"
IMMICH_WARNING = "If Immich indexes this folder, files imported here will show up there."
MAX_NAME = 40
SEEDED_KEY = "profiles_seeded"


def resolve_folder(library: Path, rel: str) -> Path:
    outside = "folder must be inside the library"
    if not isinstance(rel, str) or os.path.isabs(rel):
        raise ValueError(outside)
    base = Path(os.path.realpath(library))
    try:
        path = Path(os.path.realpath(base / rel))
        str(path).encode()
    except ValueError:
        raise ValueError("folder name has characters that are not allowed") from None
    if base not in path.parents:
        raise ValueError(outside)
    if REFUSED & {part.casefold() for part in (*Path(rel).parts, *path.relative_to(base).parts)}:
        raise ValueError("that folder is reserved and can't be used")
    return path


def get(conn, profile_id: int) -> sqlite3.Row | None:
    if not 0 < profile_id < 2**63:
        return None
    return conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()


def seed(cfg: Config) -> None:
    if not cfg.seed_name:
        return
    conn = db.connect(cfg.db_path)
    try:
        with db.transaction(conn):
            if conn.execute("SELECT 1 FROM meta WHERE key = ?", (SEEDED_KEY,)).fetchone():
                return
            try:
                name = _clean_name(cfg.seed_name)
                path = resolve_folder(cfg.library, cfg.seed_folder)
            except ValueError as e:
                log.warning("not seeding profile %r: %s", cfg.seed_name, e)
                return
            if not os.path.isdir(path):
                log.warning("not seeding profile %r: folder %r is missing", name, cfg.seed_folder)
                return
            folder = _relative(cfg.library, path)
            if not _name_taken(conn, name) and not _folder_taken(conn, cfg.library, folder):
                conn.execute("INSERT INTO profiles(name, root) VALUES (?, ?)", (name, folder))
            conn.execute("INSERT INTO meta(key, value) VALUES (?, '1')", (SEEDED_KEY,))
    finally:
        conn.close()


def _relative(library: Path, path: Path) -> str:
    return path.relative_to(os.path.realpath(library)).as_posix()


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cs") for c in text)


def _clean_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME:
        raise ValueError(f"name must be 1 to {MAX_NAME} characters")
    if _has_control(name):
        raise ValueError("name has characters that are not allowed")
    return name


def _name_taken(conn, name: str, ignore: int | None = None) -> bool:
    # SQLite's NOCASE folds ASCII only
    return any(row["id"] != ignore and row["name"].casefold() == name.casefold()
               for row in conn.execute("SELECT id, name FROM profiles"))


def _folder_taken(conn, library: Path, folder: str, ignore: int | None = None) -> bool:
    return any(row["id"] != ignore and (row["root"] == folder or _same_dir(library / row["root"], library / folder))
               for row in conn.execute("SELECT id, root FROM profiles"))


def _same_dir(a: Path, b: Path) -> bool:
    # catches what realpath does not: bind mounts and case-insensitive datasets
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _body() -> dict:
    try:
        data = request.get_json(silent=True)
    except RecursionError:
        data = None
    if not isinstance(data, dict):
        abort(400, "expected a JSON object")
    return data


def _string(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        abort(400, f"{key} must be a string")
    return value


def _name_field(data: dict) -> str:
    try:
        return _clean_name(_string(data, "name"))
    except ValueError as e:
        abort(400, str(e))


def _resolve_or_400(rel: str) -> Path:
    try:
        return resolve_folder(web.cfg().library, rel)
    except ValueError as e:
        abort(400, str(e))


def _folder_field(data: dict) -> str:
    path = _resolve_or_400(_string(data, "folder"))
    if not os.path.isdir(path):
        abort(400, "that folder does not exist")
    return _relative(web.cfg().library, path)


def _profile_json(row) -> dict:
    try:
        missing = not os.path.isdir(resolve_folder(web.cfg().library, row["root"]))
    except ValueError:
        missing = True
    immich = IMMICH_DIR in (part.casefold() for part in row["root"].split("/"))
    return {"id": row["id"], "name": row["name"], "folder": row["root"], "missing": missing,
            "warning": IMMICH_WARNING if immich else None}


def _check_free(conn, name: str | None, folder: str | None, ignore: int | None = None) -> None:
    if name is not None and _name_taken(conn, name, ignore):
        abort(409, "that name is already in use")
    if folder is not None and _folder_taken(conn, web.cfg().library, folder, ignore):
        abort(409, "that folder already belongs to another profile")


def _require(conn, profile_id: int) -> sqlite3.Row:
    row = get(conn, profile_id)
    if row is None:
        abort(404, "no such profile")
    return row


@bp.get("/api/profiles")
def list_profiles():
    rows = web.conn().execute("SELECT * FROM profiles ORDER BY id").fetchall()
    return jsonify(profiles=[_profile_json(row) for row in rows])


@bp.post("/api/profiles")
def create_profile():
    data = _body()
    name, folder = _name_field(data), _folder_field(data)
    conn = web.conn()
    with db.transaction(conn):
        _check_free(conn, name, folder)
        profile_id = conn.execute("INSERT INTO profiles(name, root) VALUES (?, ?)", (name, folder)).lastrowid
    return jsonify(_profile_json(get(conn, profile_id))), 201


@bp.patch("/api/profiles/<int:profile_id>")
def update_profile(profile_id: int):
    conn = web.conn()
    _require(conn, profile_id)
    data = _body()
    if "name" not in data and "folder" not in data:
        abort(400, "give a name or a folder")
    name = _name_field(data) if "name" in data else None
    folder = _folder_field(data) if "folder" in data else None
    with db.transaction(conn):
        row = _require(conn, profile_id)
        _check_free(conn, name, folder, ignore=profile_id)
        conn.execute("UPDATE profiles SET name = ?, root = ? WHERE id = ?",
                     (row["name"] if name is None else name, row["root"] if folder is None else folder, profile_id))
    return jsonify(_profile_json(get(conn, profile_id)))


@bp.delete("/api/profiles/<int:profile_id>")
def delete_profile(profile_id: int):
    conn = web.conn()
    with db.transaction(conn):
        _require(conn, profile_id)
        conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
    return "", 204


def _natural(name: str) -> list:
    return [int(part) if i % 2 else part for i, part in enumerate(re.split(r"(\d+)", name.casefold()))]


def _is_listable(library: Path, rel: str, entry: os.DirEntry) -> bool:
    if entry.name.startswith("."):
        return False
    try:
        if not entry.is_dir():
            return False
        resolve_folder(library, rel)
    except (OSError, ValueError):
        return False
    return True


@bp.get("/api/folders")
def list_folders():
    library = web.cfg().library
    requested = request.args.get("path", "")
    path = _resolve_or_400(requested) if requested else Path(os.path.realpath(library))
    rel = _relative(library, path) if requested else ""
    prefix = f"{rel}/" if rel else ""
    try:
        with os.scandir(path) as entries:
            names = [e.name for e in entries if _is_listable(library, prefix + e.name, e)]
    except (FileNotFoundError, NotADirectoryError):
        abort(404, "that folder does not exist")
    except PermissionError:
        abort(403, "no permission to read that folder")
    except OSError:
        abort(400, "that folder can't be read")
    parent = rel.rpartition("/")[0] if rel else None
    folders = [{"name": n, "path": prefix + n} for n in sorted(names, key=_natural)]
    return jsonify(path=rel, parent=parent, folders=folders)


@bp.post("/api/folders")
def create_folder():
    library = web.cfg().library
    requested = _string(_body(), "path")
    if requested.startswith("/"):
        abort(400, "folder must be inside the library")
    parent, _, name = requested.rpartition("/")
    if not name or name.startswith(".") or "\\" in name or _has_control(name):
        abort(400, "that folder name is not allowed")
    base = _resolve_or_400(parent) if parent else Path(os.path.realpath(library))
    if not os.path.isdir(base):
        abort(400, "the parent folder does not exist")
    rel = f"{_relative(library, base)}/{name}" if parent else name
    _resolve_or_400(rel)
    try:
        os.mkdir(base / name)
    except FileExistsError:
        abort(409, "that folder already exists")
    except PermissionError:
        abort(403, "no permission to create a folder there")
    except OSError:
        abort(400, "that folder can't be created")
    return jsonify(path=rel), 201
