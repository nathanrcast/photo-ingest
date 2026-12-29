import io
import random
import struct
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from photo_ingest.config import HEADER_SIZE
from photo_ingest.media import read_info, read_info_file
from photo_ingest.models import DateSource, MediaInfo

TZ = "Etc/GMT+7"
DATE = "2026:12:26 12:48:39"
ISO = "2026-12-26T12:48:39"

SHORT, LONG, ASCII = 3, 4, 2


def tiff(order="<", magic=42, date=DATE, model="ILCE-6500", orientation=6, preview=None, subs=()):
    """A TIFF with IFD0, an Exif IFD and optional SubIFDs; preview and subs are (offset, length)."""
    out = bytearray((b"II" if order == "<" else b"MM") + struct.pack(order + "HI", magic, 0))

    def data(raw):
        offset = len(out)
        out.extend(raw)
        return offset

    def entry(tag, kind, value):
        if kind == ASCII:
            raw = value.encode() + b"\0"
            count = len(raw)
        else:
            values = value if isinstance(value, list) else [value]
            raw = struct.pack(f"{order}{len(values)}{'H' if kind == SHORT else 'I'}", *values)
            count = len(values)
        inline = raw.ljust(4, b"\0") if len(raw) <= 4 else struct.pack(order + "I", data(raw))
        return struct.pack(order + "HHI", tag, kind, count) + inline

    def ifd(entries):
        return data(struct.pack(order + "H", len(entries)) + b"".join(entries) + bytes(4))

    def preview_entries(p):
        return [entry(0x0201, LONG, p[0]), entry(0x0202, LONG, p[1])] if p else []

    entries = [entry(0x0110, ASCII, model), entry(0x0112, SHORT, orientation)]
    entries += preview_entries(preview)
    if date is not None:
        entries.append(entry(0x8769, LONG, ifd([entry(0x9003, ASCII, date)])))
    if subs:
        entries.append(entry(0x014A, LONG, [ifd(preview_entries(p)) for p in subs]))
    struct.pack_into(order + "I", out, 4, ifd(entries))
    return bytes(out)


def jpeg(date=DATE, model="ILCE-6500", orientation=8):
    exif = Image.Exif()
    exif[0x0110] = model
    exif[0x0112] = orientation
    exif[0x8769] = {0x9003: date}
    out = io.BytesIO()
    Image.new("RGB", (32, 24)).save(out, "JPEG", exif=exif)
    return out.getvalue()


def box(kind, body, large=False):
    if large:
        return struct.pack(">I4sQ", 1, kind, 16 + len(body)) + body
    return struct.pack(">I4s", 8 + len(body), kind) + body


def seconds_1904(*when):
    return int((datetime(*when, tzinfo=UTC) - datetime(1904, 1, 1, tzinfo=UTC)).total_seconds())


def mvhd(seconds, version=0):
    times = struct.pack(">II" if version == 0 else ">QQ", seconds, seconds)
    return box(b"mvhd", bytes([version, 0, 0, 0]) + times + bytes(88))


def mp4(seconds, version=0, large=False, moov_last=True, padding=100):
    moov = box(b"moov", box(b"free", b"x" * 8) + mvhd(seconds, version), large)
    mdat = box(b"mdat", bytes(padding), large)
    parts = [mdat, moov] if moov_last else [moov, mdat]
    return box(b"ftyp", b"XAVC\0\0\0\0") + b"".join(parts)


XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<NonRealTimeMeta xmlns="urn:schemas-professionalDisc:nonRealTimeMeta:ver.2.00" lastUpdate="2025-01-01T00:00:00-07:00">
\t<CreationDate value="2024-12-07T10:09:58-07:00"/>
\t<Device manufacturer="Sony" modelName="ILCE-6500" serialNo="1"/>
</NonRealTimeMeta>
"""


class MediaCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def both(self, data, name):
        path = self.dir / name
        path.write_bytes(data)
        from_file = read_info_file(path, TZ)
        self.assertEqual(read_info(data[:HEADER_SIZE], name, len(data), TZ), from_file)
        return from_file


class TiffTest(MediaCase):
    def test_every_variant_and_byte_order(self):
        for name, magic in [("a.ARW", 42), ("a.nef", 42), ("a.cr2", 42), ("a.dng", 42),
                            ("a.orf", 0x4F52), ("a.orf", 0x5352), ("a.rw2", 0x55)]:
            for order in "<>":
                with self.subTest(name=name, magic=magic, order=order):
                    data = tiff(order, magic, preview=(1000, 500)) + bytes(2000)
                    self.assertEqual(self.both(data, name),
                                     MediaInfo(ISO, DateSource.EXIF, "ILCE-6500", 6, 1000, 500))

    def test_short_model_is_inline(self):
        self.assertEqual(self.both(tiff(model="A7"), "a.arw").model, "A7")

    def test_preview_past_header_is_checked_against_size(self):
        header = tiff(preview=(HEADER_SIZE + 10, 500))
        info = read_info(header, "a.arw", HEADER_SIZE + 510, TZ)
        self.assertEqual((info.preview_offset, info.preview_length), (HEADER_SIZE + 10, 500))
        info = read_info(header, "a.arw", HEADER_SIZE + 509, TZ)
        self.assertEqual((info.preview_offset, info.preview_length), (None, None))

    def test_preview_from_sub_ifds(self):
        for subs in ([(900, 50)], [(900, 50), (1000, 500), (1600, 80)]):
            with self.subTest(subs=subs):
                info = self.both(tiff(subs=subs) + bytes(3000), "a.nef")
                self.assertEqual((info.preview_offset, info.preview_length), max(subs, key=lambda p: p[1]))

    def test_dates(self):
        for raw in ("0000:00:00 00:00:00", "    :  :     :  :  ", "", "2026:02:30 10:00:00", "nonsense", None):
            with self.subTest(raw=raw):
                info = self.both(tiff(date=raw), "a.arw")
                self.assertEqual((info.captured_at, info.date_source, info.model), (None, None, "ILCE-6500"))
        self.assertEqual(self.both(tiff(date="1970:01:01 00:00:00"), "a.arw").captured_at, "1970-01-01T00:00:00")

    def test_bad_orientation(self):
        self.assertEqual(self.both(tiff(orientation=99), "a.arw").orientation, 1)

    def test_types_without_a_reader(self):
        for name in ("a.cr3", "a.raf", "a.heic", "a.mts", "a.avi", "a.txt", "noextension"):
            self.assertEqual(self.both(tiff(), name), MediaInfo())


class JpegTest(MediaCase):
    def test_exif(self):
        self.assertEqual(self.both(jpeg(), "a.JPG"), MediaInfo(ISO, DateSource.EXIF, "ILCE-6500", 8))

    def test_truncated_header(self):
        data = jpeg() + bytes(HEADER_SIZE)
        self.assertEqual(read_info(data[:len(jpeg()) - 20], "a.jpeg", len(data), TZ).captured_at, ISO)

    def test_no_exif(self):
        out = io.BytesIO()
        Image.new("RGB", (8, 8)).save(out, "JPEG")
        self.assertEqual(self.both(out.getvalue(), "a.jpg"), MediaInfo())


class Mp4Test(MediaCase):
    def test_box_layouts(self):
        t = seconds_1904(2025, 12, 18, 23, 28, 5)
        for version in (0, 1):
            for large in (False, True):
                for moov_last in (False, True):
                    with self.subTest(version=version, large=large, moov_last=moov_last):
                        info = self.both(mp4(t, version, large, moov_last), "C0005.MP4")
                        self.assertEqual(info, MediaInfo("2025-12-18T16:28:05", DateSource.MP4))

    def test_converts_to_timezone_across_midnight(self):
        data = mp4(seconds_1904(2026, 1, 1, 3, 0, 0))
        self.assertEqual(self.both(data, "a.mov").captured_at, "2025-12-31T20:00:00")

    def test_moov_past_header(self):
        data = mp4(seconds_1904(2025, 6, 1, 19, 0, 0), padding=HEADER_SIZE * 2)
        path = self.dir / "a.mp4"
        path.write_bytes(data)
        self.assertEqual(read_info_file(path, TZ).captured_at, "2025-06-01T12:00:00")
        self.assertEqual(read_info(data[:HEADER_SIZE], "a.mp4", len(data), TZ), MediaInfo())

    def test_zero_and_absurd(self):
        for seconds, version in [(0, 0), (1, 0), (2**63, 1), (2**40, 1)]:
            with self.subTest(seconds=seconds):
                self.assertEqual(self.both(mp4(seconds, version), "a.mp4"), MediaInfo())


class XmlTest(MediaCase):
    def test_sony_sidecar(self):
        self.assertEqual(self.both(XML, "C0005M01.XML"),
                         MediaInfo("2024-12-07T10:09:58", DateSource.SIDECAR, "ILCE-6500"))

    def test_prefixed_namespace(self):
        data = b'<n:Meta xmlns:n="x"><n:CreationDate value="2024-12-07T10:09:58Z"/></n:Meta>'
        self.assertEqual(self.both(data, "a.xml").captured_at, "2024-12-07T10:09:58")

    def test_refuses_declarations(self):
        for declaration in (b'<!DOCTYPE a [<!ENTITY b "c">]>', b'<!ENTITY b "c">'):
            self.assertEqual(self.both(declaration + XML, "a.xml"), MediaInfo())

    def test_bad_date(self):
        data = XML.replace(b"2024-12-07T", b"2024-13-07T")
        self.assertIsNone(self.both(data, "a.xml").captured_at)


class HostileTest(MediaCase):
    def test_fuzz_never_raises(self):
        samples = [
            ("a.arw", tiff(preview=(100, 50))),
            ("a.nef", tiff(">", subs=[(100, 50), (200, 60)])),
            ("a.jpg", jpeg()),
            ("a.mp4", mp4(seconds_1904(2025, 1, 1), 1, True)),
            ("a.mov", mp4(seconds_1904(2025, 1, 1), moov_last=False)),
            ("a.xml", XML),
        ]
        rng = random.Random(2)
        for name, sample in samples:
            path = self.dir / name
            for _ in range(400):
                data = bytearray(sample[:rng.randint(0, len(sample))] if rng.random() < 0.3 else sample)
                for _ in range(rng.randint(1, 8)):
                    if data:
                        at = rng.randrange(len(data))
                        patch = rng.choice([b"\xff" * 4, bytes(4), bytes([rng.randrange(256)])])
                        data[at : at + len(patch)] = patch
                path.write_bytes(data)
                read_info(bytes(data), name, len(data), TZ)
                read_info(bytes(data), name, 2**80, TZ)
                read_info_file(path, TZ)


if __name__ == "__main__":
    unittest.main()
