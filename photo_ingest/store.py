"""Receive chunks into a .part file, verify it, and publish it without ever overwriting."""

import errno
import hashlib
import os
import re
import stat
import threading
import time
import unicodedata
from contextlib import contextmanager, suppress
from pathlib import Path

from .config import CHUNK_SIZE, PART_DIR

_UPLOAD_ID = re.compile(r"[0-9a-f]{32}-[0-9]+")
_PART_NAME = re.compile(_UPLOAD_ID.pattern + r"\.part")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_NOFOLLOW | os.O_NONBLOCK

_MAX_MTIME_MS = 253_402_300_799_000  # end of year 9999

_guard = threading.Lock()
_locks: dict[tuple[str, str], list] = {}  # key -> [lock, number of users]
# (root, part name) -> (dev, ino, size) of what verify() approved; publish() links nothing else
_verified: dict[tuple[str, str], tuple[int, int, int]] = {}


class StoreError(Exception):
    """The message is safe to show the user."""


class DestExists(StoreError):
    pass


class NoSpace(StoreError):
    pass


@contextmanager
def _os_errors(action: str):
    try:
        yield
    except OSError as e:
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            raise NoSpace("The NAS is out of space") from e
        raise StoreError(f"Could not {action}: {e.strerror or 'I/O error'}") from e


@contextmanager
def _lock(key: tuple[str, str]):
    """One lock per upload: verify() holds it for minutes on a large video."""
    with _guard:
        entry = _locks.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _guard:
            entry[1] -= 1
            if not entry[1]:
                del _locks[key]


def _part_name(upload_id: str) -> str:
    if not _UPLOAD_ID.fullmatch(upload_id):
        raise StoreError("Invalid upload id")
    return upload_id + ".part"


@contextmanager
def _part_dir(root: Path, create: bool = False):
    path = os.path.join(root, PART_DIR)
    if create:
        with suppress(FileExistsError):
            os.mkdir(path)
    try:
        fd = os.open(path, _DIR)
    except OSError as e:
        if e.errno in (errno.ENOTDIR, errno.ELOOP):
            raise StoreError(f"{PART_DIR} is not a real folder") from e
        raise
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open(name: str, flags: int, dir_fd: int):
    fd = os.open(name, flags | _FILE, 0o666, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _own_part(fd: int) -> os.stat_result | None:
    """None if the part is also linked elsewhere: it may be a library file, so it must not change."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise StoreError("The upload is not a regular file")
    return info if info.st_nlink == 1 else None


def _content_id(f) -> tuple[str, int]:
    digests, size = hashlib.sha256(), 0
    while chunk := f.read(CHUNK_SIZE):
        digests.update(hashlib.sha256(chunk).digest())
        size += len(chunk)
    return digests.hexdigest(), size


def content_id_of(path: Path) -> str:
    with _os_errors("read the file"), open(path, "rb") as f:
        return _content_id(f)[0]


def safe_name(name: str) -> str:
    if not name or name.startswith("."):
        raise StoreError("Invalid file name")
    if "/" in name or "\\" in name or any(unicodedata.category(c) in ("Cc", "Cs") for c in name):
        raise StoreError("Invalid file name")
    if len(name.encode()) > 255:
        raise StoreError("File name is too long")
    return name


def write_chunk(root: Path, upload_id: str, index: int, data: bytes, sha256: str) -> None:
    name = _part_name(upload_id)
    if index < 0 or not 0 < len(data) <= CHUNK_SIZE:
        raise StoreError("Invalid chunk")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise StoreError("Chunk was damaged in transfer")
    start = index * CHUNK_SIZE
    key = (os.path.realpath(root), name)
    with _lock(key), _os_errors("save the file"), _part_dir(root, create=True) as parts:
        _verified.pop(key, None)
        flags = os.O_WRONLY
        if index == 0:
            # a new inode rather than truncation: the old one may be linked into the library
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=parts)
            flags |= os.O_CREAT | os.O_EXCL
        try:
            with _open(name, flags, parts) as fd:
                info = _own_part(fd)
                # the longer size is this same chunk sent again after its answer was lost
                if info is None or info.st_size not in (start, start + len(data)):
                    raise StoreError("Chunk is out of order")
                os.ftruncate(fd, start)
                try:
                    os.lseek(fd, start, os.SEEK_SET)
                    view = memoryview(data)
                    while view:
                        view = view[os.write(fd, view):]
                except BaseException:
                    try:
                        os.ftruncate(fd, start)
                    except OSError:
                        os.unlink(name, dir_fd=parts)
                    raise
        except FileNotFoundError as e:
            raise StoreError("Chunk is out of order") from e


def verify(root: Path, upload_id: str, content_id: str, size: int) -> Path:
    name = _part_name(upload_id)
    key = (os.path.realpath(root), name)
    with _lock(key), _os_errors("verify the file"), _part_dir(root, create=size == 0) as parts:
        _verified.pop(key, None)
        if size == 0:
            # an empty file has no chunks, so nothing has created its part
            with suppress(FileExistsError), _open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, parts):
                pass
        try:
            with _open(name, os.O_RDONLY, parts) as fd:
                ok = _own_part(fd) is not None
                os.fsync(fd)
            if ok:
                with _open(name, os.O_RDONLY, parts) as fd:
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                    info = os.fstat(fd)
                    with open(fd, "rb", closefd=False) as f:
                        ok = _content_id(f) == (content_id, size)
        except FileNotFoundError:
            raise
        except OSError:
            # after a failed fsync a second one can succeed with the data lost
            with suppress(OSError):
                os.unlink(name, dir_fd=parts)
            raise
        if not ok:
            os.unlink(name, dir_fd=parts)
            raise StoreError("Verification failed, the file must be sent again")
        _verified[key] = (info.st_dev, info.st_ino, size)
    return Path(root) / PART_DIR / name


@contextmanager
def _dest_folder(root: str, folder: str):
    """Open `folder`, creating what is missing, without leaving `root` through a symlink."""
    real = Path(os.path.realpath(folder))
    if not real.is_relative_to(root) or PART_DIR in real.relative_to(root).parts:
        raise StoreError("Destination is outside the profile folder")
    fd = os.open(root, _DIR)
    try:
        for part in real.relative_to(root).parts:
            with suppress(FileExistsError):
                os.mkdir(part, dir_fd=fd)
            os.fsync(fd)
            child = os.open(part, _DIR, dir_fd=fd)
            previous, fd = fd, child
            os.close(previous)
        yield fd
    finally:
        os.close(fd)


def publish(part: Path, dest: Path, root: Path, mtime_ms: int) -> None:
    if type(mtime_ms) is not int or not 0 <= mtime_ms <= _MAX_MTIME_MS:
        raise StoreError("Invalid file time")
    root_real = os.path.realpath(root)
    name, target = part.name, safe_name(dest.name)
    if not _PART_NAME.fullmatch(name) or os.path.realpath(part.parent) != os.path.join(root_real, PART_DIR):
        raise StoreError("Not an upload of this profile")
    key = (root_real, name)
    with _lock(key), _os_errors("publish the file"), _part_dir(root_real) as parts:
        with _open(name, os.O_RDONLY, parts) as fd:
            info = _own_part(fd)
            if info is None or _verified.get(key) != (info.st_dev, info.st_ino, info.st_size):
                raise StoreError("The upload has not been verified")
            with _dest_folder(root_real, str(dest.parent)) as folder:
                os.utime(fd, ns=(mtime_ms * 1_000_000, mtime_ms * 1_000_000))
                os.fsync(fd)
                try:
                    os.link(name, target, src_dir_fd=parts, dst_dir_fd=folder, follow_symlinks=False)
                except FileExistsError as e:
                    raise DestExists("A file with that name already exists") from e
                del _verified[key]
                os.fsync(folder)
        # the file is published; a leftover part is harmless and clean_stale removes it
        with suppress(OSError):
            os.unlink(name, dir_fd=parts)


def discard(root: Path, upload_id: str) -> None:
    name = _part_name(upload_id)
    key = (os.path.realpath(root), name)
    with _lock(key), _os_errors("discard the upload"), suppress(FileNotFoundError):
        with _part_dir(root) as parts:
            _verified.pop(key, None)
            os.unlink(name, dir_fd=parts)


def check_space(root: Path, incoming: int, min_free: int) -> None:
    with _os_errors("check free space"):
        fs = os.statvfs(root)
    if fs.f_bavail * fs.f_frsize < incoming + min_free:
        raise NoSpace("Not enough free space on the NAS")


def clean_stale(root: Path, max_age_days: int = 7) -> int:
    cutoff = time.time() - max_age_days * 86400
    real, removed = os.path.realpath(root), 0
    with _os_errors("clean up old uploads"), suppress(FileNotFoundError):
        with _part_dir(root) as parts:
            for name in os.listdir(parts):
                if not _PART_NAME.fullmatch(name):
                    continue
                with _lock((real, name)), suppress(FileNotFoundError):
                    info = os.stat(name, dir_fd=parts, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        os.unlink(name, dir_fd=parts)
                        _verified.pop((real, name), None)
                        removed += 1
    return removed
