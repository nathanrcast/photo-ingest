import errno
import hashlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from photo_ingest import store
from photo_ingest.config import CHUNK_SIZE, PART_DIR

UID = "a" * 32 + "-1"
UID2 = "b" * 32 + "-2"
MTIME_MS = 1766778519000
EMPTY_ID = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def cid(data, size):
    return sha(b"".join(hashlib.sha256(data[i:i + size]).digest() for i in range(0, len(data), size)))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "root"
        self.outside = self.base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.dest = self.root / "2026" / "2026-12-26" / "DSC1.ARW"

    def part(self, uid=UID):
        return self.root / PART_DIR / f"{uid}.part"

    def send(self, data, uid=UID):
        size = store.CHUNK_SIZE
        for i in range(0, len(data), size):
            chunk = data[i:i + size]
            store.write_chunk(self.root, uid, i // size, chunk, sha(chunk))

    def upload(self, data, uid=UID):
        self.send(data, uid)
        return store.verify(self.root, uid, cid(data, store.CHUNK_SIZE), len(data))


class Small(Base):
    DATA = b"0123456789"

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(store, "CHUNK_SIZE", 4)
        patch.start()
        self.addCleanup(patch.stop)

    def chunk(self, index, data, uid=UID):
        store.write_chunk(self.root, uid, index, data, sha(data))


class ChunkTest(Small):
    def test_round_trip(self):
        part = self.upload(self.DATA)
        self.assertEqual(part, self.part())
        store.publish(part, self.dest, self.root, MTIME_MS)
        self.assertEqual(self.dest.read_bytes(), self.DATA)
        self.assertEqual(self.dest.stat().st_mtime_ns, MTIME_MS * 1_000_000)
        self.assertEqual(self.dest.stat().st_nlink, 1)
        self.assertFalse(part.exists())

    def test_bad_hash_touches_nothing(self):
        with self.assertRaises(store.StoreError):
            store.write_chunk(self.root, UID, 0, b"abcd", sha(b"abce"))
        self.assertFalse((self.root / PART_DIR).exists())
        self.chunk(0, b"0123")
        with self.assertRaises(store.StoreError):
            store.write_chunk(self.root, UID, 0, b"abcd", sha(b"abce"))
        self.assertEqual(self.part().read_bytes(), b"0123")

    def test_missing_reordered_and_bad_sizes(self):
        for index, data in ((1, b"4567"), (-1, b"a"), (0, b""), (0, b"01234")):
            with self.subTest(index=index, data=data), self.assertRaises(store.StoreError):
                self.chunk(index, data)
        self.chunk(0, b"0123")
        with self.assertRaises(store.StoreError):
            self.chunk(2, b"89")
        self.assertEqual(self.part().read_bytes(), b"0123")

    def test_nothing_after_a_short_chunk(self):
        self.chunk(0, b"01")
        with self.assertRaises(store.StoreError):
            self.chunk(1, b"45")
        self.assertEqual(self.part().read_bytes(), b"01")

    def test_resend_and_restart(self):
        for index, data in ((0, b"0123"), (0, b"0123"), (1, b"4567"), (1, b"4567"), (2, b"89"), (2, b"89")):
            self.chunk(index, data)
        self.assertEqual(self.part().read_bytes(), self.DATA)
        with self.assertRaises(store.StoreError):
            self.chunk(1, b"4567")
        self.chunk(0, b"new")
        self.assertEqual(self.part().read_bytes(), b"new")

    def test_full_disk_leaves_no_partial_chunk(self):
        self.chunk(0, b"0123")
        real = os.write

        def half_then_full(fd, data):
            if len(data) < 4:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(fd, data[:2])

        for code in (errno.ENOSPC, errno.EDQUOT):
            with mock.patch.object(store.os, "write", side_effect=OSError(code, "full")), \
                    self.assertRaises(store.NoSpace):
                self.chunk(1, b"4567")
        with mock.patch.object(store.os, "write", side_effect=half_then_full), self.assertRaises(store.NoSpace):
            self.chunk(1, b"4567")
        self.assertEqual(self.part().read_bytes(), b"0123")
        with self.assertRaises(store.StoreError):
            self.chunk(2, b"89")
        self.chunk(1, b"4567")
        self.chunk(2, b"89")
        store.verify(self.root, UID, cid(self.DATA, 4), 10)

    def test_other_os_errors(self):
        with mock.patch.object(store.os, "write", side_effect=OSError(errno.EIO, "I/O error")), \
                self.assertRaises(store.StoreError) as caught:
            self.chunk(0, b"0123")
        self.assertNotIsInstance(caught.exception, store.NoSpace)
        self.assertNotIn(str(self.root), str(caught.exception))


class VerifyTest(Small):
    def test_corrupted_part_is_discarded(self):
        self.send(self.DATA)
        self.part().write_bytes(b"0123456x89")
        with self.assertRaises(store.StoreError):
            store.verify(self.root, UID, cid(self.DATA, 4), 10)
        self.assertFalse(self.part().exists())

    def test_wrong_size_and_missing_part(self):
        self.send(self.DATA)
        with self.assertRaises(store.StoreError):
            store.verify(self.root, UID, cid(self.DATA, 4), 11)
        self.assertFalse(self.part().exists())
        with self.assertRaises(store.StoreError):
            store.verify(self.root, UID, cid(self.DATA, 4), 10)

    def test_failed_fsync_discards(self):
        self.send(self.DATA)
        with mock.patch.object(store.os, "fsync", side_effect=OSError(errno.ENOSPC, "full")), \
                self.assertRaises(store.NoSpace):
            store.verify(self.root, UID, cid(self.DATA, 4), 10)
        self.assertFalse(self.part().exists())

    def test_empty_file(self):
        part = store.verify(self.root, UID, EMPTY_ID, 0)
        store.publish(part, self.dest, self.root, MTIME_MS)
        self.assertEqual(self.dest.read_bytes(), b"")
        with self.assertRaises(store.StoreError):
            store.verify(self.root, UID2, cid(b"x", 4), 0)
        self.assertFalse(self.part(UID2).exists())


class PublishTest(Small):
    def test_existing_file_untouched_and_part_kept(self):
        self.dest.parent.mkdir(parents=True)
        self.dest.write_bytes(b"original")
        os.utime(self.dest, ns=(1_000, 1_000))
        part = self.upload(self.DATA)
        with self.assertRaises(store.DestExists):
            store.publish(part, self.dest, self.root, MTIME_MS)
        self.assertEqual(self.dest.read_bytes(), b"original")
        self.assertEqual(self.dest.stat().st_mtime_ns, 1_000)
        other = self.dest.with_name("DSC1-2.ARW")
        store.publish(part, other, self.root, MTIME_MS)
        self.assertEqual(other.read_bytes(), self.DATA)

    def test_two_threads_one_name(self):
        for attempt in range(20):
            dest = self.dest.with_name(f"{attempt}.ARW")
            uploads = [(self.upload(b"first", UID), b"first"), (self.upload(b"second", UID2), b"second")]
            barrier, results = threading.Barrier(2), {}

            def run(part, data):
                barrier.wait()
                try:
                    store.publish(part, dest, self.root, MTIME_MS)
                    results[data] = "won"
                except store.DestExists:
                    results[data] = "exists"

            threads = [threading.Thread(target=run, args=u) for u in uploads]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(results.values()), ["exists", "won"])
            self.assertEqual(results[dest.read_bytes()], "won")

    def test_only_verified_parts(self):
        self.send(self.DATA)
        with self.assertRaises(store.StoreError):
            store.publish(self.part(), self.dest, self.root, MTIME_MS)
        part = self.upload(self.DATA)
        self.chunk(0, b"oops")
        with self.assertRaises(store.StoreError):
            store.publish(part, self.dest, self.root, MTIME_MS)
        self.assertFalse(self.dest.exists())

    def test_part_still_linked_to_a_library_file(self):
        """A crash between link and unlink leaves both names on one file."""
        part = self.upload(self.DATA)
        self.dest.parent.mkdir(parents=True)
        os.link(part, self.dest)
        before = self.dest.stat().st_mtime_ns
        with self.assertRaises(store.StoreError):
            store.publish(part, self.dest.with_name("b.ARW"), self.root, MTIME_MS)
        with self.assertRaises(store.StoreError):
            self.chunk(2, b"zz")
        self.chunk(0, b"zzzz")
        self.assertEqual(self.dest.read_bytes(), self.DATA)
        self.assertEqual(self.dest.stat().st_mtime_ns, before)

        os.unlink(part)
        os.link(self.dest, part)
        with self.assertRaises(store.StoreError):
            store.verify(self.root, UID, cid(self.DATA, 4), 10)
        self.assertFalse(part.exists())
        self.assertEqual(self.dest.read_bytes(), self.DATA)

    def test_destination_outside_root(self):
        part = self.upload(self.DATA)
        (self.root / "2025").symlink_to(self.outside)
        for dest in (self.outside / "x.ARW", self.root / ".." / "outside" / "x.ARW",
                     self.root / "2025" / "2025-01-01" / "x.ARW", self.root / PART_DIR / "x.ARW",
                     self.root / "2026" / ".."):
            with self.subTest(dest=dest), self.assertRaises(store.StoreError):
                store.publish(part, dest, self.root, MTIME_MS)
        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertTrue(part.exists())

    def test_symlink_as_destination_name(self):
        part = self.upload(self.DATA)
        self.dest.parent.mkdir(parents=True)
        self.dest.symlink_to(self.outside / "x.ARW")
        with self.assertRaises(store.DestExists):
            store.publish(part, self.dest, self.root, MTIME_MS)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_foreign_part_path(self):
        stray = self.outside / f"{UID}.part"
        stray.write_bytes(b"x")
        with self.assertRaises(store.StoreError):
            store.publish(stray, self.dest, self.root, MTIME_MS)

    def test_full_disk(self):
        part = self.upload(self.DATA)
        with mock.patch.object(store.os, "link", side_effect=OSError(errno.ENOSPC, "full")), \
                self.assertRaises(store.NoSpace):
            store.publish(part, self.dest, self.root, MTIME_MS)
        self.assertFalse(self.dest.exists())
        self.assertTrue(part.exists())


    def test_bad_mtime(self):
        part = self.upload(b"abcdef")
        for bad in (10**30, -1, 1.5, True, None):
            with self.assertRaises(store.StoreError):
                store.publish(part, self.dest, self.root, bad)
        self.assertFalse(self.dest.exists())
        store.publish(part, self.dest, self.root, MTIME_MS)


class LockTest(Small):
    def test_slow_verify_blocks_only_its_own_upload(self):
        self.send(b"abcdef")
        reading, go_on = threading.Event(), threading.Event()
        real = store._content_id

        def slow(f):
            reading.set()
            go_on.wait(10)
            return real(f)

        with mock.patch.object(store, "_content_id", slow):
            t = threading.Thread(target=store.verify, args=(self.root, UID, cid(b"abcdef", store.CHUNK_SIZE), 6))
            t.start()
            try:
                self.assertTrue(reading.wait(10))
                for i in range(200):
                    self.send(b"xyz", f"{i:032x}-1")
                self.assertTrue(t.is_alive())
            finally:
                go_on.set()
                t.join()
        self.assertEqual(store._locks, {})


class PathTest(Small):
    def test_upload_ids(self):
        for bad in ("", "../x", "a" * 32, "A" * 32 + "-1", "a" * 32 + "-", "a" * 31 + "-1", UID + "\n", UID + "/.."):
            for call in (lambda: self.chunk(0, b"a", bad), lambda: store.verify(self.root, bad, EMPTY_ID, 0),
                         lambda: store.discard(self.root, bad)):
                with self.subTest(bad=bad), self.assertRaises(store.StoreError):
                    call()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_symlinked_part_dir(self):
        (self.root / PART_DIR).symlink_to(self.outside)
        (self.outside / f"{UID}.part").write_bytes(b"keep")
        for call in (lambda: self.chunk(0, b"a"), lambda: store.verify(self.root, UID, EMPTY_ID, 0),
                     lambda: store.discard(self.root, UID), lambda: store.clean_stale(self.root, -1)):
            with self.assertRaises(store.StoreError):
                call()
        self.assertEqual((self.outside / f"{UID}.part").read_bytes(), b"keep")

    def test_symlinked_part(self):
        victim = self.outside / "victim"
        victim.write_bytes(b"0123")
        (self.root / PART_DIR).mkdir()
        self.part().symlink_to(victim)
        with self.assertRaises(store.StoreError):
            self.chunk(1, b"4567")
        with self.assertRaises(store.StoreError):
            store.verify(self.root, UID, cid(b"0123", 4), 4)
        self.part().unlink(missing_ok=True)
        self.part().symlink_to(victim)
        self.chunk(0, b"new!")
        self.assertEqual(victim.read_bytes(), b"0123")
        self.assertFalse(self.part().is_symlink())

    def test_safe_name(self):
        for good in ("DSC01234.ARW", "C0005M01.XML", "Ünïcode (1).jpg", "a" * 255):
            self.assertEqual(store.safe_name(good), good)
        for bad in ("", ".", "..", ".photo-ingest", "._DSC.ARW", "a/b", "/etc", "a\\b", "a\0b", "a\nb",
                    "a\x7f", "a\udcff", "a" * 256, "é" * 128):
            with self.subTest(bad=bad), self.assertRaises(store.StoreError):
                store.safe_name(bad)


class CleanupTest(Small):
    def test_discard(self):
        store.discard(self.root, UID)
        self.chunk(0, b"0123")
        self.chunk(0, b"0123", UID2)
        store.discard(self.root, UID)
        store.discard(self.root, UID)
        self.assertFalse(self.part().exists())
        self.assertTrue(self.part(UID2).exists())

    def test_clean_stale(self):
        self.assertEqual(store.clean_stale(self.root), 0)
        self.assertEqual(store.clean_stale(self.base / "nope"), 0)
        parts = self.root / PART_DIR
        (parts / "sub").mkdir(parents=True)
        (parts / ("c" * 32 + "-3.part")).mkdir()
        (parts / ("d" * 32 + "-4.part")).symlink_to(self.outside)
        kept = [parts / "notes.txt", parts / "x.part", parts / f"{UID}.part.bak", parts / "sub" / f"{UID}.part",
                self.root / f"{UID}.part", self.part(UID2)]
        for path in [*kept, self.part()]:
            path.write_bytes(b"x")
        old = time.time() - 8 * 86400
        for path in [*kept[:-1], self.part(), parts / ("c" * 32 + "-3.part")]:
            os.utime(path, (old, old))
        self.assertEqual(store.clean_stale(self.root), 1)
        self.assertFalse(self.part().exists())
        self.assertTrue(all(p.exists() for p in kept))
        self.assertTrue((parts / ("d" * 32 + "-4.part")).is_symlink())

    def test_check_space(self):
        store.check_space(self.root, 1, 0)
        with self.assertRaises(store.NoSpace):
            store.check_space(self.root, 1, 1 << 62)
        with self.assertRaises(store.StoreError):
            store.check_space(self.base / "nope", 1, 0)


class RealSizeTest(Base):
    def test_documented_vectors(self):
        doc = (Path(__file__).parent.parent / "docs" / "api.md").read_text()
        for uid, data in ((UID, b"abc"), (UID2, bytes(CHUNK_SIZE + 1))):
            part = self.upload(data, uid)
            found = store.content_id_of(part)
            self.assertIn(found, doc)
            self.assertEqual(found, cid(data, CHUNK_SIZE))
        path = self.base / "empty"
        path.touch()
        self.assertEqual(store.content_id_of(path), EMPTY_ID)


if __name__ == "__main__":
    unittest.main()
