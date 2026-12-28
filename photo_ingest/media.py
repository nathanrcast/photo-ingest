"""Capture date, camera model, orientation and embedded preview of card files."""

import io
import os
import re
import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO
from zoneinfo import ZoneInfo

from .models import DateSource, MediaInfo

TIFF_EXTENSIONS = frozenset({".arw", ".nef", ".cr2", ".dng", ".orf", ".rw2"})
JPEG_EXTENSIONS = frozenset({".jpg", ".jpeg"})
MP4_EXTENSIONS = frozenset({".mp4", ".mov"})

TIFF_MAGICS = frozenset({42, 0x4F52, 0x5352, 0x55})  # TIFF, ORF "RO"/"RS", RW2
TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 7: 1, 13: 4}

MAX_ENTRIES = 512
MAX_VALUE = 256
MAX_SUB_IFDS = 8
MAX_SEGMENTS = 128
MAX_BOXES = 1024
MAX_XML = 1024 * 1024

TAG_MODEL = 0x0110
TAG_ORIENTATION = 0x0112
TAG_SUB_IFDS = 0x014A
TAG_PREVIEW_OFFSET = 0x0201
TAG_PREVIEW_LENGTH = 0x0202
TAG_EXIF_IFD = 0x8769
TAG_DATE_ORIGINAL = 0x9003

MP4_EPOCH = datetime(1904, 1, 1, tzinfo=UTC)

EXIF_DATE = re.compile(rb"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)")
XML_DATE = re.compile(
    r"<(?:[\w.-]{1,32}:)?CreationDate\s(?:[^<>]{0,256}?\s)?value\s{0,8}=\s{0,8}"
    r"""["'](\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)"""
)
XML_MODEL = re.compile(r"""<(?:[\w.-]{1,32}:)?Device\s(?:[^<>]{0,256}?\s)?modelName\s{0,8}=\s{0,8}["']([^"'<>]{1,64})["']""")


def read_info(header: bytes, name: str, size: int, tz: str) -> MediaInfo:
    return _read(io.BytesIO(header), name, size, ZoneInfo(tz))


def read_info_file(path: Path, tz: str, name: str | None = None) -> MediaInfo:
    """`name` gives the file type when the path does not, as with a .part file."""
    zone = ZoneInfo(tz)
    with open(path, "rb") as f:
        return _read(f, name or Path(path).name, os.fstat(f.fileno()).st_size, zone)


def _read(f: BinaryIO, name: str, size: int, zone: ZoneInfo) -> MediaInfo:
    ext = os.path.splitext(name)[1].lower()
    # OSError is left to the caller: a failed read must not pass for "no date".
    try:
        if ext in TIFF_EXTENSIONS:
            return _tiff(f, size)
        if ext in JPEG_EXTENSIONS:
            return _jpeg(f)
        if ext in MP4_EXTENSIONS:
            return _mp4(f, size, zone)
        if ext == ".xml":
            return _xml(f)
    except (ValueError, OverflowError, IndexError, struct.error):
        pass
    return MediaInfo()


def _at(f: BinaryIO, offset: int, length: int) -> bytes:
    f.seek(offset)
    return f.read(length)


def _date(parts) -> str | None:
    try:
        return datetime(*map(int, parts)).isoformat()
    except ValueError:
        return None


def _text(raw: str) -> str | None:
    return "".join(c for c in raw if c.isprintable()).strip() or None


def _ifd(f: BinaryIO, order: str, offset: int) -> dict[int, tuple[int, int, bytes]]:
    if offset < 8:
        return {}
    head = _at(f, offset, 2)
    if len(head) < 2:
        return {}
    count = min(struct.unpack(order + "H", head)[0], MAX_ENTRIES)
    data = f.read(count * 12)
    entries = {}
    for i in range(0, len(data) - 11, 12):
        tag, kind, n = struct.unpack_from(order + "HHI", data, i)
        entries.setdefault(tag, (kind, n, data[i + 8 : i + 12]))
    return entries


def _value(f: BinaryIO, order: str, entry: tuple[int, int, bytes]) -> bytes:
    kind, count, inline = entry
    total = count * TYPE_SIZES.get(kind, 0)
    if total <= 4:
        return inline[:total]
    return _at(f, struct.unpack(order + "I", inline)[0], min(total, MAX_VALUE))


def _numbers(f: BinaryIO, order: str, entry, limit: int = 1) -> list[int]:
    if entry is None or entry[0] not in (3, 4, 13):
        return []
    code = "H" if entry[0] == 3 else "I"
    data = _value(f, order, entry)
    width = struct.calcsize(code)
    n = min(len(data) // width, limit)
    return list(struct.unpack_from(f"{order}{n}{code}", data))


def _number(f: BinaryIO, order: str, entry) -> int | None:
    found = _numbers(f, order, entry)
    return found[0] if found else None


def _preview(f: BinaryIO, order: str, ifd: dict, size: int) -> tuple[int, int] | None:
    offset = _number(f, order, ifd.get(TAG_PREVIEW_OFFSET))
    length = _number(f, order, ifd.get(TAG_PREVIEW_LENGTH))
    if not offset or not length or offset + length > size:
        return None
    return offset, length


def _tiff(f: BinaryIO, size: int) -> MediaInfo:
    head = _at(f, 0, 8)
    order = {b"II": "<", b"MM": ">"}.get(head[:2])
    if order is None or len(head) < 8:
        return MediaInfo()
    magic, first = struct.unpack(order + "HI", head[2:])
    if magic not in TIFF_MAGICS:
        return MediaInfo()
    ifd0 = _ifd(f, order, first)

    captured_at = None
    exif_offset = _number(f, order, ifd0.get(TAG_EXIF_IFD))
    if exif_offset:
        entry = _ifd(f, order, exif_offset).get(TAG_DATE_ORIGINAL)
        if entry and entry[0] == 2:
            match = EXIF_DATE.match(_value(f, order, entry))
            if match:
                captured_at = _date(match.groups())

    model = None
    entry = ifd0.get(TAG_MODEL)
    if entry and entry[0] == 2:
        model = _text(_value(f, order, entry).split(b"\0")[0][:64].decode("ascii", "replace"))

    orientation = _number(f, order, ifd0.get(TAG_ORIENTATION))

    preview = _preview(f, order, ifd0, size)
    if preview is None:
        subs = _numbers(f, order, ifd0.get(TAG_SUB_IFDS), MAX_SUB_IFDS)
        found = [p for p in (_preview(f, order, _ifd(f, order, o), size) for o in subs) if p]
        preview = max(found, key=lambda p: p[1], default=None)

    return MediaInfo(
        captured_at=captured_at,
        date_source=DateSource.EXIF if captured_at else None,
        model=model,
        orientation=orientation if orientation in range(1, 9) else 1,
        preview_offset=preview[0] if preview else None,
        preview_length=preview[1] if preview else None,
    )


def _jpeg(f: BinaryIO) -> MediaInfo:
    if _at(f, 0, 2) != b"\xff\xd8":
        return MediaInfo()
    pos = 2
    for _ in range(MAX_SEGMENTS):
        head = _at(f, pos, 4)
        if len(head) < 4 or head[0] != 0xFF:
            break
        marker = head[1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            pos += 2
            continue
        if marker in (0xD9, 0xDA):
            break
        length = struct.unpack(">H", head[2:])[0]
        if length < 2:
            break
        if marker == 0xE1:
            data = _at(f, pos + 4, length - 2)
            if data.startswith(b"Exif\0\0"):
                tiff = data[6:]
                # No preview for JPEG: the UI shows the file itself.
                return _tiff(io.BytesIO(tiff), 0)
        pos += 2 + length
    return MediaInfo()


def _boxes(f: BinaryIO, start: int, end: int):
    """Yields (type, body start, box end) for the boxes between start and end."""
    pos = start
    for _ in range(MAX_BOXES):
        if pos + 8 > end:
            return
        head = _at(f, pos, 16)
        if len(head) < 8:
            return
        length, kind = struct.unpack_from(">I4s", head)
        body = 8
        if length == 1:
            if len(head) < 16:
                return
            length, body = struct.unpack_from(">Q", head, 8)[0], 16
        elif length == 0:
            length = end - pos
        if length < body:
            return
        yield kind, pos + body, min(pos + length, end)
        pos += length


def _mp4(f: BinaryIO, size: int, zone: ZoneInfo) -> MediaInfo:
    for kind, start, end in _boxes(f, 0, size):
        if kind != b"moov":
            continue
        for child, body, child_end in _boxes(f, start, end):
            if child != b"mvhd":
                continue
            data = _at(f, body, min(12, child_end - body))
            if len(data) >= 8 and data[0] == 0:
                seconds = struct.unpack_from(">I", data, 4)[0]
            elif len(data) >= 12 and data[0] == 1:
                seconds = struct.unpack_from(">Q", data, 4)[0]
            else:
                return MediaInfo()
            taken = MP4_EPOCH + timedelta(seconds=seconds)
            # Zero (1904) and other pre-Unix values mean the field was never set properly.
            if not 1970 <= taken.year < 2100:
                return MediaInfo()
            local = taken.astimezone(zone).replace(tzinfo=None)
            return MediaInfo(captured_at=local.isoformat(), date_source=DateSource.MP4)
    return MediaInfo()


def _xml(f: BinaryIO) -> MediaInfo:
    text = _at(f, 0, MAX_XML).decode("utf-8", "replace")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        return MediaInfo()
    date = XML_DATE.search(text)
    captured_at = _date(date.groups()) if date else None
    model = XML_MODEL.search(text)
    return MediaInfo(
        captured_at=captured_at,
        date_source=DateSource.SIDECAR if captured_at else None,
        model=_text(model.group(1)) if model else None,
    )
