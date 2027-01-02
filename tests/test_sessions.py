import hashlib
import os
import threading
import unittest
from datetime import UTC, datetime
from unittest import mock

from photo_ingest import db, sessions, store
from photo_ingest.app import create_app
from photo_ingest.config import CHUNK_SIZE, HEADER_SIZE, PART_DIR
from tests import HEADERS, PASSWORD, temp_config
from tests.test_media import XML, mp4, seconds_1904, tiff

MTIME = 1766778519000  # 2025-12-26 12:48:39 at UTC-7
DAY = "2026-12-26"
FOLDER = f"Photos/2026/{DAY}"
CARD = "CARD/DCIM/100MSDCF"


def arw(tag="a", when="2026:12:26 12:48:39"):
    return tiff(date=when) + tag.encode() * 64


def content_id(data):
    digests = b"".join(hashlib.sha256(data[i:i + CHUNK_SIZE]).digest() for i in range(0, len(data), CHUNK_SIZE))
    return hashlib.sha256(digests).hexdigest()


def card(**files):
    return {f"{CARD}/{name.replace('_', '.')}": data for name, data in files.items()}


class SessionCase(unittest.TestCase):
    def setUp(self):
        self.cfg = temp_config(self, seed_name="Alex", seed_folder="Photos")
        self.photos = self.cfg.library / "Photos"
        self.photos.mkdir()
        self.app = create_app(self.cfg)
        self.client = self.login()

    def login(self):
        client = self.app.test_client()
        client.post("/login", data={"password": PASSWORD})
        return client

    def post(self, url, client=None, **kw):
        return (client or self.client).post(url, headers=HEADERS, **kw)

    def library_file(self, rel, data):
        path = self.cfg.library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def library_files(self):
        return sorted(p.relative_to(self.cfg.library).as_posix() for p in self.cfg.library.rglob("*")
                      if p.is_file() and PART_DIR not in p.parts)

    def ledger(self):
        conn = db.connect(self.cfg.db_path)
        try:
            return conn.execute("SELECT * FROM ledger ORDER BY id").fetchall()
        finally:
            conn.close()

    def create(self, files, profile=1, mtime=MTIME):
        manifest = [{"path": p, "size": len(d), "mtime_ms": mtime} for p, d in files.items()]
        response = self.post("/api/sessions", json={"profile_id": profile, "files": manifest})
        self.assertEqual(response.status_code, 201, response.json)
        sid = response.json["session_id"]
        self.data = {f["id"]: files[f["path"]] for f in response.json["files"]}
        for f in response.json["files"]:
            if f["status"] == "pending":
                got = self.post(f"/api/sessions/{sid}/files/{f['id']}/header", data=self.data[f["id"]][:HEADER_SIZE])
                self.assertEqual(got.status_code, 200, got.json)
        return sid

    def plan(self, sid):
        response = self.client.get(f"/api/sessions/{sid}/plan")
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def prepare(self, files, **kw):
        sid = self.create(files, **kw)
        planned = self.plan(sid)
        for file_id in planned["need_hash"]:
            got = self.post(f"/api/sessions/{sid}/files/{file_id}/hash",
                            json={"content_id": content_id(self.data[file_id])})
            self.assertEqual(got.status_code, 200, got.json)
        return sid, self.plan(sid)

    @staticmethod
    def items(planned):
        groups = [*planned["days"], *planned["held"]]
        files = [f for g in groups for f in g["files"]] + planned["unsupported"]
        return {f["path"].rsplit("/", 1)[1]: f for f in files}

    def select(self, sid, ids):
        response = self.post(f"/api/sessions/{sid}/selection", json={"file_ids": ids})
        self.assertEqual(response.status_code, 200, response.json)

    def put(self, sid, file_id, data, index=0, client=None):
        part = data[index * CHUNK_SIZE:(index + 1) * CHUNK_SIZE]
        return (client or self.client).put(
            f"/api/sessions/{sid}/files/{file_id}/chunks/{index}", data=part,
            headers={**HEADERS, "X-Chunk-SHA256": hashlib.sha256(part).hexdigest()})

    def send(self, sid, file_id):
        data = self.data[file_id]
        for index in range((len(data) + CHUNK_SIZE - 1) // CHUNK_SIZE):
            got = self.put(sid, file_id, data, index)
            self.assertEqual(got.status_code, 204, got.data)

    def finish(self, sid, file_id, client=None):
        return self.post(f"/api/sessions/{sid}/files/{file_id}/finish", client=client,
                         json={"content_id": content_id(self.data[file_id])})

    def upload(self, sid, file_id):
        self.send(sid, file_id)
        response = self.finish(sid, file_id)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def report(self, sid):
        return self.client.get(f"/api/sessions/{sid}").json

    def run_import(self, files, **kw):
        sid, planned = self.prepare(files, **kw)
        ids = [f["id"] for f in self.items(planned).values() if f["selected"]]
        self.select(sid, ids)
        for file_id in ids:
            self.upload(sid, file_id)
        return sid, planned, ids


class ImportTest(SessionCase):
    def test_import_then_again_uploads_nothing(self):
        files = card(DSC1_ARW=arw("one"), DSC2_ARW=arw("two"))
        sid, _, ids = self.run_import(files)
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1.ARW", f"{FOLDER}/DSC2.ARW"])
        self.assertEqual((self.photos / "2026" / DAY / "DSC1.ARW").stat().st_mtime_ns, MTIME * 1_000_000)
        report = self.report(sid)
        self.assertTrue(report["safe_to_format"])
        self.assertEqual(report["counts"]["imported"], 2)
        self.assertEqual(report["bytes_imported"], sum(map(len, files.values())))

        sid, planned, ids = self.run_import(files)
        self.assertEqual(ids, [])
        self.assertEqual(planned["need_hash"], [])
        self.assertEqual({f["status"] for f in self.items(planned).values()}, {"already"})
        self.assertTrue(self.report(sid)["safe_to_format"])
        self.assertEqual(len(self.ledger()), 2)

    def test_imported_by_another_session_meanwhile(self):
        files = card(DSC1_ARW=arw())
        first = self.create(files)
        self.run_import(files)
        self.assertEqual(self.items(self.plan(first))["DSC1.ARW"]["status"], "already")
        self.assertTrue(self.report(first)["safe_to_format"])

    def test_two_chunks(self):
        files = card(DSC1_ARW=arw("big") + os.urandom(1000) + bytes(CHUNK_SIZE))
        sid, _, _ = self.run_import(files)
        self.assertEqual((self.photos / "2026" / DAY / "DSC1.ARW").read_bytes(), next(iter(files.values())))

    def test_same_content_in_ledger_skips_even_when_edited(self):
        files = card(DSC1_ARW=arw())
        self.run_import(files)
        with open(self.photos / "2026" / DAY / "DSC1.ARW", "ab") as f:
            f.write(b"edited")
        sid, planned, ids = self.run_import(files, mtime=MTIME + 60_000)
        self.assertEqual(len(planned["need_hash"]), 0)
        self.assertEqual(self.items(planned)["DSC1.ARW"]["status"], "already")
        self.assertTrue(self.report(sid)["safe_to_format"])

    def test_removed_since_import(self):
        files = card(DSC1_ARW=arw())
        self.run_import(files)
        (self.photos / "2026" / DAY / "DSC1.ARW").unlink()
        for mtime in (MTIME, MTIME + 60_000):  # by quick match, then by content
            sid, planned, ids = self.run_import(files, mtime=mtime)
            item = self.items(planned)["DSC1.ARW"]
            self.assertEqual((item["status"], item["selected"], item["dest"]),
                             ("removed", False, f"{FOLDER}/DSC1.ARW"))
            self.assertFalse(self.report(sid)["safe_to_format"])
        self.select(sid, [item["id"]])
        self.assertEqual(self.upload(sid, item["id"])["status"], "imported")
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1.ARW"])

    def test_replaced_file_does_not_count_as_the_old_one(self):
        first, second = card(DSC1_ARW=arw("first")), card(DSC1_ARW=arw("other"))
        sid, _, _ = self.run_import(first)
        (self.photos / "2026" / DAY / "DSC1.ARW").unlink()
        self.run_import(second, mtime=MTIME + 60_000)
        report = self.report(sid)
        self.assertFalse(report["safe_to_format"])
        self.assertEqual(report["blocking"][0]["status"], "removed")
        _, planned = self.prepare(first)
        self.assertEqual(self.items(planned)["DSC1.ARW"]["status"], "removed")

    def test_hand_imported_file_in_a_suffixed_folder(self):
        data = arw()
        self.library_file(f"{FOLDER}_Birthday/dsc1.arw", data)
        sid, planned, ids = self.run_import(card(DSC1_ARW=data))
        item = self.items(planned)["DSC1.ARW"]
        self.assertEqual((item["status"], item["dest"]), ("already", f"{FOLDER}_Birthday/dsc1.arw"))
        self.assertEqual((ids, len(self.ledger())), ([], 1))
        self.assertTrue(self.report(sid)["safe_to_format"])

    def test_equal_size_different_content_is_a_conflict(self):
        self.library_file(f"{FOLDER}/DSC1.ARW", arw("old"))
        files = card(DSC1_ARW=arw("new"), DSC1_JPG=b"jpg bytes")
        sid, planned = self.prepare(files)
        items = self.items(planned)
        self.assertEqual(items["DSC1.ARW"]["dest"], f"{FOLDER}/DSC1-2.ARW")
        self.assertTrue(items["DSC1.ARW"]["renamed"])
        # the JPG has no date of its own and stays with its RAW
        self.assertEqual(items["DSC1.JPG"]["dest"], f"{FOLDER}/DSC1-2.JPG")
        self.select(sid, [f["id"] for f in items.values()])
        for name in ("DSC1.JPG", "DSC1.ARW"):
            self.upload(sid, items[name]["id"])
        self.assertEqual(self.library_files(),
                         [f"{FOLDER}/DSC1-2.ARW", f"{FOLDER}/DSC1-2.JPG", f"{FOLDER}/DSC1.ARW"])
        self.assertEqual((self.photos / "2026" / DAY / "DSC1.ARW").read_bytes(), arw("old"))

    def test_different_size_needs_no_hash(self):
        self.library_file(f"{FOLDER}/DSC1.ARW", b"short")
        _, planned = self.prepare(card(DSC1_ARW=arw()))
        self.assertEqual(planned["need_hash"], [])
        self.assertTrue(self.items(planned)["DSC1.ARW"]["renamed"])

    def test_one_name_twice_on_a_card(self):
        files = {"CARD/DCIM/100MSDCF/DSC1.ARW": arw("one"), "CARD/DCIM/101MSDCF/DSC1.ARW": arw("two")}
        sid, planned = self.prepare(files)
        planned_files = planned["days"][0]["files"]
        self.assertEqual([f["dest"] for f in planned_files], [f"{FOLDER}/DSC1.ARW", f"{FOLDER}/DSC1-2.ARW"])
        self.select(sid, [f["id"] for f in planned_files])
        for f in reversed(planned_files):
            self.upload(sid, f["id"])
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1-2.ARW", f"{FOLDER}/DSC1.ARW"])
        self.assertEqual((self.photos / "2026" / DAY / "DSC1.ARW").read_bytes(), arw("one"))

    def test_clip_and_sidecar(self):
        files = {"CARD/PRIVATE/M4ROOT/CLIP/C0005.MP4": mp4(seconds_1904(2025, 1, 1), padding=HEADER_SIZE),
                 "CARD/PRIVATE/M4ROOT/CLIP/C0005M01.XML": XML}
        self.library_file("Photos/2024/2024-12-07/C0005.MP4", b"someone else")
        sid, _, _ = self.run_import(files)
        self.assertEqual(self.library_files(), ["Photos/2024/2024-12-07/C0005-2.MP4",
                                                "Photos/2024/2024-12-07/C0005-2M01.XML",
                                                "Photos/2024/2024-12-07/C0005.MP4"])
        self.assertTrue(self.report(sid)["safe_to_format"])

    def test_late_moov_moves_the_file_to_its_real_day(self):
        data = mp4(seconds_1904(2025, 6, 2, 3, 0, 0), padding=HEADER_SIZE * 2)
        sid, planned = self.prepare({"CARD/PRIVATE/C0001.MP4": data})
        item = self.items(planned)["C0001.MP4"]
        self.assertEqual((planned["days"][0]["day"], item["date_source"]), ("2025-12-26", "mtime"))
        self.select(sid, [item["id"]])
        done = self.upload(sid, item["id"])
        self.assertEqual((done["dest"], done["date_source"], done["captured_at"]),
                         ("Photos/2025/2025-06-01/C0001.MP4", "mp4", "2025-06-01T20:00:00"))

    def test_unbelievable_date_in_the_complete_file_is_held(self):
        data = mp4(seconds_1904(1990, 1, 1), padding=HEADER_SIZE * 2)
        sid, planned = self.prepare({"CARD/PRIVATE/C0001.MP4": data})
        item = self.items(planned)["C0001.MP4"]
        self.select(sid, [item["id"]])
        self.assertEqual(self.upload(sid, item["id"])["status"], "held")
        self.assertEqual(self.finish(sid, item["id"]).json["status"], "held")  # the first answer was lost
        self.assertEqual((self.library_files(), self.ledger()), ([], []))
        planned = self.plan(sid)
        self.assertEqual(planned["held"][0]["camera_date"], "1989-12-31")

    def test_held_until_dated(self):
        sid, planned = self.prepare(card(DSC1_ARW=arw(when="1970:01:01 00:00:00")))
        item = planned["held"][0]["files"][0]
        self.assertEqual((planned["held"][0]["camera_date"], item["status"], item["selected"], item["dest"]),
                         ("1970-01-01", "held", False, None))
        self.assertFalse(self.report(sid)["safe_to_format"])
        for bad in ("1999-12-31", "2999-01-01", "2025-02-30", "20250101", 5):
            got = self.post(f"/api/sessions/{sid}/dates", json={"file_ids": [item["id"]], "date": bad})
            self.assertEqual(got.status_code, 400, bad)
        for _ in range(2):  # the first answer was lost
            planned = self.post(f"/api/sessions/{sid}/dates",
                                json={"file_ids": [item["id"]], "date": "2025-03-04"}).json
        item = planned["days"][0]["files"][0]
        self.assertEqual((item["status"], item["selected"], item["date_source"], item["captured_at"]),
                         ("new", True, "manual", "2025-03-04T00:00:00"))
        self.select(sid, [item["id"]])
        done = self.upload(sid, item["id"])
        self.assertEqual((done["dest"], done["selected"]), ("Photos/2025/2025-03-04/DSC1.ARW", False))

    def test_mtime_uses_local_midnight(self):
        before = int(datetime(2026, 1, 1, 6, 59, 59, tzinfo=UTC).timestamp() * 1000)
        _, planned = self.prepare(card(DSC1_JPG=b"no exif"), mtime=before)
        self.assertEqual(planned["days"][0]["day"], "2025-12-31")

    def test_two_files_matching_one_past_import_are_compared(self):
        first = {f"{CARD}/DSC1.ARW": arw("a")}
        self.run_import(first)
        other = CARD.rsplit("/", 1)[0] + "/101MSDCF/DSC1.ARW"
        files = {**first, other: arw("b")}
        sid = self.create(files)
        self.assertEqual(sorted(self.plan(sid)["need_hash"]), sorted(self.data))
        sid, planned = self.prepare(files)
        status = {f["path"]: f["status"] for d in planned["days"] for f in d["files"]}
        self.assertEqual(status, {f"{CARD}/DSC1.ARW": "already", other: "new"})
        self.assertFalse(self.report(sid)["safe_to_format"])

    def test_equal_size_alone_asks_for_no_comparison(self):
        self.run_import(card(DSC1_ARW=arw("a")))
        sid = self.create(card(DSC2_ARW=arw("b", "2026:12:26 12:48:40"), DSC3_ARW=arw("c")), mtime=MTIME + 60_000)
        burst = [i for i, data in self.data.items() if data == arw("c")]
        self.assertEqual(self.plan(sid)["need_hash"], burst)

    def test_past_import_under_another_name_is_found(self):
        self.run_import(card(DSC1_ARW=arw()))
        _, planned = self.prepare(card(DSC9_ARW=arw()), mtime=MTIME + 60_000)
        self.assertEqual(self.items(planned)["DSC9.ARW"]["status"], "already")

    def test_missed_comparison_never_makes_a_duplicate(self):
        self.run_import(card(DSC1_ARW=arw()))
        conn = db.connect(self.cfg.db_path)
        conn.execute("UPDATE ledger SET captured_at = '2020-01-01T00:00:00'")
        conn.close()
        sid = self.create(card(DSC9_ARW=arw()), mtime=MTIME + 60_000)
        self.assertEqual(self.plan(sid)["need_hash"], [])
        file_id = next(iter(self.data))
        self.select(sid, [file_id])
        self.assertEqual(self.upload(sid, file_id)["status"], "already")
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1.ARW"])

    def test_file_time_before_1970(self):
        self.run_import(card(DSC1_ARW=arw()), mtime=-5000)
        self.assertEqual((self.photos / "2026" / DAY / "DSC1.ARW").stat().st_mtime, 0)

    def test_another_profiles_import_is_announced(self):
        (self.cfg.library / "Sam").mkdir()
        other = self.post("/api/profiles", json={"name": "Sam", "folder": "Sam"}).json["id"]
        files = card(DSC1_ARW=arw())
        self.run_import(files, profile=other)
        for mtime in (MTIME, MTIME + 60_000):  # by quick match, then by content
            if mtime != MTIME:
                self.library_file(f"{FOLDER}/DSC1.ARW", arw("z"))  # same size, so a hash is wanted
            _, planned = self.prepare(files, mtime=mtime)
            self.assertEqual(planned["warnings"], ["1 of these files was already imported for Sam."])
            self.assertEqual(self.items(planned)["DSC1.ARW"]["status"], "new")


class SkippedTest(SessionCase):
    def skipped(self):
        conn = db.connect(self.cfg.db_path)
        try:
            return [tuple(r) for r in conn.execute("SELECT profile_id, path FROM skipped ORDER BY path")]
        finally:
            conn.close()

    def skip(self, files, **kw):
        sid, _ = self.prepare(files, **kw)
        self.select(sid, [])
        return sid

    def states(self, files, **kw):
        _, planned = self.prepare(files, **kw)
        groups = [*planned["days"], *planned["held"]]
        return {f["path"]: (f["status"], f["selected"]) for g in groups for f in g["files"]}

    def test_left_out_file_comes_back_unselected_until_imported(self):
        files = card(DSC1_ARW=arw("one"), DSC2_ARW=arw("two"))
        sid, planned = self.prepare(files)
        one = self.items(planned)["DSC1.ARW"]["id"]
        self.select(sid, [one])
        self.upload(sid, one)
        self.assertEqual(self.skipped(), [(1, "100MSDCF/DSC2.ARW")])

        sid, planned = self.prepare(files)
        two = self.items(planned)["DSC2.ARW"]
        self.assertEqual((two["status"], two["selected"]), ("new", False))
        self.select(sid, [])
        report = self.report(sid)
        self.assertEqual((report["safe_to_format"], [f["name"] for f in report["blocking"]]), (False, ["DSC2.ARW"]))

        self.select(sid, [two["id"]])
        self.assertEqual(self.skipped(), [])
        self.upload(sid, two["id"])
        self.assertTrue(self.report(sid)["safe_to_format"])

    def test_only_the_same_file_of_the_same_person(self):
        files = card(DSC1_ARW=arw())
        self.skip(files)
        path = f"{CARD}/DSC1.ARW"
        self.assertEqual(self.states(files, mtime=MTIME + 2000)[path], ("new", False))
        self.assertEqual(self.states({"100MSDCF/DSC1.ARW": arw()}), {"100MSDCF/DSC1.ARW": ("new", False)})
        self.assertEqual(self.states(files, mtime=MTIME + 2001)[path], ("new", True))
        other = path.replace("100MSDCF", "101MSDCF")
        self.assertEqual(self.states({**files, other: arw()}), {path: ("new", False), other: ("new", True)})
        (self.cfg.library / "Sam").mkdir()
        sam = self.post("/api/profiles", json={"name": "Sam", "folder": "Sam"}).json["id"]
        self.assertEqual(self.states(files, profile=sam)[path], ("new", True))

    def test_holds_through_a_comparison(self):
        self.library_file(f"{FOLDER}/DSC1.ARW", arw("b"))
        files = card(DSC1_ARW=arw("a"))
        sid = self.create(files)
        self.assertEqual(self.plan(sid)["need_hash"], list(self.data))
        self.skip(files)
        self.assertEqual(self.states(files), {f"{CARD}/DSC1.ARW": ("new", False)})

    def test_remembers_only_a_confirmed_selection(self):
        undated = {f"{CARD}/DSC2.ARW": arw(when="1970:01:01 00:00:00")}
        sid, planned = self.prepare({**card(DSC1_ARW=arw()), **undated})
        self.assertEqual(self.skipped(), [])
        with mock.patch.object(store, "check_space", side_effect=store.NoSpace("full")):
            self.assertEqual(self.post(f"/api/sessions/{sid}/selection", json={"file_ids": []}).status_code, 507)
        self.assertEqual(self.skipped(), [])
        self.select(sid, [])
        self.assertEqual(self.skipped(), [(1, "100MSDCF/DSC1.ARW")])

    def test_failed_upload_is_not_a_skip(self):
        files = card(DSC1_ARW=arw())
        sid, planned = self.prepare(files)
        file_id = self.items(planned)["DSC1.ARW"]["id"]
        self.select(sid, [file_id])
        self.post(f"/api/sessions/{sid}/files/{file_id}/fail", json={"reason": "card removed"})
        self.assertEqual(self.states(files), {f"{CARD}/DSC1.ARW": ("new", True)})


class SafetyTest(SessionCase):
    def test_deselected_unsupported_and_partial_folder_block(self):
        files = card(DSC1_ARW=arw("one"), DSC2_ARW=arw("two"))
        sid, planned = self.prepare(files)
        one = self.items(planned)["DSC1.ARW"]["id"]
        self.select(sid, [one])
        self.upload(sid, one)
        report = self.report(sid)
        self.assertEqual((report["safe_to_format"], [f["name"] for f in report["blocking"]]), (False, ["DSC2.ARW"]))

        sid, planned = self.prepare({**files, f"{CARD}/notes.txt": b"x", f"{CARD}/.DS_Store": b"x"})
        two = self.items(planned)["DSC2.ARW"]["id"]
        self.select(sid, [two])
        self.upload(sid, two)
        report = self.report(sid)
        self.assertEqual((report["safe_to_format"], [f["name"] for f in report["blocking"]]), (False, ["notes.txt"]))

        sid, _, _ = self.run_import({"100MSDCF/DSC1.ARW": arw("one")})
        self.assertFalse(self.report(sid)["safe_to_format"])

    def test_a_card_folder_is_not_the_card(self):
        sid, _, _ = self.run_import({"PRIVATE/M4ROOT/CLIP/DSC1.ARW": arw()})
        report = self.report(sid)
        self.assertEqual((report["is_card"], report["safe_to_format"], report["blocking"]), (False, False, []))

    def lookalikes(self):
        other = CARD.rsplit("/", 1)[0] + "/101MSDCF/DSC1.ARW"
        return {f"{CARD}/DSC1.ARW": arw("a"), other: arw("b")}

    def test_lookalike_is_not_vouched_for_by_an_import_of_this_session(self):
        sid, planned, ids = self.run_import_only_first(self.lookalikes())
        self.assertEqual(self.plan(sid)["need_hash"], ids[1:])
        self.assertFalse(self.report(sid)["safe_to_format"])

    def run_import_only_first(self, files):
        sid, planned = self.prepare(files)
        ids = sorted(self.data)
        self.select(sid, ids[:1])
        self.upload(sid, ids[0])
        return sid, planned, ids

    def test_lookalike_is_not_vouched_for_once_the_other_is_hashed(self):
        files = self.lookalikes()
        self.run_import(dict([next(iter(files.items()))]))
        sid = self.create(files)
        first, second = sorted(self.data)
        self.assertEqual(sorted(self.plan(sid)["need_hash"]), [first, second])
        self.post(f"/api/sessions/{sid}/files/{first}/hash", json={"content_id": content_id(self.data[first])})
        self.assertEqual(self.plan(sid)["need_hash"], [second])
        self.assertFalse(self.report(sid)["safe_to_format"])

    def test_emptied_library_file_does_not_count(self):
        files = card(DSC1_ARW=arw())
        self.run_import(files)
        (self.photos / "2026" / DAY / "DSC1.ARW").write_bytes(b"")
        sid, planned = self.prepare(files)
        self.assertEqual(self.items(planned)["DSC1.ARW"]["status"], "removed")
        self.assertFalse(self.report(sid)["safe_to_format"])

    def test_changed_profile_folder_starts_over(self):
        files = card(DSC1_ARW=arw())
        first, _, _ = self.run_import(files)
        (self.cfg.library / "Other").mkdir()
        self.client.patch("/api/profiles/1", headers=HEADERS, json={"folder": "Other"})
        self.assertFalse(self.report(first)["safe_to_format"])
        sid, _, ids = self.run_import(files)
        self.assertEqual(len(ids), 1)
        self.assertTrue(self.report(sid)["safe_to_format"])
        self.assertEqual(self.library_files(), [f"Other/2026/{DAY}/DSC1.ARW", f"{FOLDER}/DSC1.ARW"])

    def test_renamed_day_folder_is_found_again(self):
        files = card(DSC1_ARW=arw("a"), DSC2_ARW=arw("b"))
        self.run_import(files)
        (self.photos / "2026" / DAY).rename(self.photos / "2026" / f"{DAY}_Xmas")
        sid, planned = self.prepare(files)
        self.assertEqual({f["status"] for f in self.items(planned).values()}, {"already"})
        self.assertTrue(self.report(sid)["safe_to_format"])
        self.assertEqual(self.prepare(files)[1]["need_hash"], [])

    def test_removed_file_with_a_different_namesake_does_not_loop(self):
        files = card(DSC1_ARW=arw("a"))
        self.run_import(files)
        path = self.photos / "2026" / DAY / "DSC1.ARW"
        path.unlink()
        self.library_file(f"Photos/2026/{DAY}_Xmas/DSC1.ARW", arw("b"))
        _, planned = self.prepare(files)
        self.assertEqual(planned["need_hash"], [])
        self.assertEqual(self.items(planned)["DSC1.ARW"]["status"], "removed")

    def test_strange_file_name(self):
        name = "\U0010ffff\U0010ffff.ARW"
        sid, _, _ = self.run_import({f"{CARD}/{name}": arw()})
        self.assertTrue(self.report(sid)["safe_to_format"])

    def test_empty_session_is_not_safe(self):
        sid = self.create({"CARD/DCIM/.DS_Store": b"x"})
        self.assertFalse(self.report(sid)["safe_to_format"])

    def start(self, data=None):
        sid, planned = self.prepare(card(DSC1_ARW=data or arw()))
        file_id = self.items(planned)["DSC1.ARW"]["id"]
        self.select(sid, [file_id])
        return sid, file_id

    def test_lost_finish_answer(self):
        sid, file_id = self.start()
        first = self.upload(sid, file_id)
        again = self.finish(sid, file_id)
        self.assertEqual((again.status_code, again.json), (200, first))
        self.assertEqual(self.put(sid, file_id, self.data[file_id]).status_code, 409)
        wrong = self.post(f"/api/sessions/{sid}/files/{file_id}/finish", json={"content_id": "0" * 64})
        self.assertEqual(wrong.status_code, 409)

    def test_crash_between_publish_and_ledger(self):
        sid, file_id = self.start()
        self.send(sid, file_id)
        with mock.patch.object(sessions.Ledger, "add", side_effect=RuntimeError("crash")):
            self.assertEqual(self.finish(sid, file_id).status_code, 503)
        self.assertEqual((self.ledger(), self.report(sid)["safe_to_format"]), ([], False))
        self.assertEqual(self.upload(sid, file_id)["status"], "already")
        self.assertEqual((self.library_files(), len(self.ledger())), ([f"{FOLDER}/DSC1.ARW"], 1))

    def test_folder_fsync_failure_after_the_link(self):
        sid, file_id = self.start()
        self.send(sid, file_id)
        real = store.publish

        def publish(*args):
            real(*args)
            raise store.StoreError("Could not publish the file: I/O error")

        with mock.patch.object(store, "publish", publish):
            self.assertEqual(self.finish(sid, file_id).status_code, 503)
        self.assertEqual(self.upload(sid, file_id)["status"], "already")
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1.ARW"])

    def test_name_taken_while_publishing(self):
        for other, status, expected in ((b"different", "imported", ["DSC1-2.ARW", "DSC1.ARW"]),
                                        (None, "already", ["DSC1.ARW"])):
            with self.subTest(status=status):
                for path in self.library_files():
                    (self.cfg.library / path).unlink()
                data = arw(status)
                sid, file_id = self.start(data)
                self.send(sid, file_id)
                real, raced = store.publish, []

                def publish(part, dest, root, mtime_ms):
                    if not raced:
                        raced.append(dest)
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(other or data)
                    return real(part, dest, root, mtime_ms)

                with mock.patch.object(store, "publish", publish):
                    self.assertEqual(self.finish(sid, file_id).json["status"], status)
                self.assertEqual(self.library_files(), [f"{FOLDER}/{n}" for n in expected])

    def race(self, calls):
        results, barrier = [None] * len(calls), threading.Barrier(len(calls))

        def run(i, sid, file_id, client):
            barrier.wait()
            results[i] = self.finish(sid, file_id, client=client)

        threads = [threading.Thread(target=run, args=(i, *c, self.login())) for i, c in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([r.status_code for r in results], [200] * len(calls), [r.json for r in results])
        return [r.json["status"] for r in results]

    def test_two_threads_finishing_the_same_name(self):
        files = {"CARD/DCIM/100MSDCF/DSC1.ARW": arw("one"), "CARD/DCIM/101MSDCF/DSC1.ARW": arw("two")}
        sid, planned = self.prepare(files)
        ids = [f["id"] for f in planned["days"][0]["files"]]
        self.select(sid, ids)
        for file_id in ids:
            self.send(sid, file_id)
        self.assertEqual(self.race([(sid, i) for i in ids]), ["imported", "imported"])
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1-2.ARW", f"{FOLDER}/DSC1.ARW"])

    def test_two_threads_finishing_one_file_and_one_content(self):
        files = {"CARD/DCIM/100MSDCF/DSC1.ARW": arw(), "CARD/DCIM/101MSDCF/DSC1.ARW": arw()}
        sid, planned = self.prepare(files)
        first, second = (f["id"] for f in planned["days"][0]["files"])
        self.select(sid, [first, second])
        self.send(sid, first)
        self.assertEqual(self.race([(sid, first), (sid, first)]), ["imported", "imported"])
        self.send(sid, second)
        self.assertEqual(self.finish(sid, second).json["status"], "already")
        self.assertEqual(self.library_files(), [f"{FOLDER}/DSC1.ARW"])

    def test_missing_profile_folder(self):
        sid, file_id = self.start()
        self.send(sid, file_id)
        self.photos.rename(self.cfg.library / "Moved")
        self.assertEqual(self.finish(sid, file_id).status_code, 503)
        self.assertEqual(self.put(sid, file_id, self.data[file_id]).status_code, 503)
        self.assertEqual(self.client.get(f"/api/sessions/{sid}/plan").status_code, 503)
        got = self.post("/api/sessions", json={"profile_id": 1, "files": []})
        self.assertEqual(got.status_code, 503)
        self.assertFalse(self.photos.exists())
        self.assertEqual(self.report(sid)["counts"]["failed"], 1)

    def test_bad_chunks_and_verification(self):
        sid, file_id = self.start()
        url = f"/api/sessions/{sid}/files/{file_id}/chunks"
        data = self.data[file_id]
        good = hashlib.sha256(data).hexdigest()

        def put(index, body, digest):
            return self.client.put(f"{url}/{index}", data=body,
                                   headers={**HEADERS, "X-Chunk-SHA256": digest}).status_code

        self.assertEqual(put(1, data, good), 400)
        self.assertEqual(put(10**30, data, good), 400)
        self.assertEqual(put(0, data, "nope"), 400)
        self.assertEqual(put(0, data, "0" * 64), 422)
        self.assertEqual(put(0, data[:-1], hashlib.sha256(data[:-1]).hexdigest()), 400)
        self.assertEqual(self.finish(sid, file_id).status_code, 422)
        self.assertEqual(self.report(sid)["counts"]["failed"], 1)
        self.send(sid, file_id)
        wrong = self.post(f"/api/sessions/{sid}/files/{file_id}/finish", json={"content_id": "0" * 64})
        self.assertEqual(wrong.status_code, 422)
        self.assertEqual(self.upload(sid, file_id)["status"], "imported")

    def test_fail_and_retry(self):
        sid, file_id = self.start()
        got = self.post(f"/api/sessions/{sid}/files/{file_id}/fail", json={"reason": "card removed"})
        self.assertEqual((got.json["status"], got.json["reason"]), ("failed", "card removed"))
        self.assertEqual(self.upload(sid, file_id)["status"], "imported")
        got = self.post(f"/api/sessions/{sid}/files/{file_id}/fail", json={"reason": "late"})
        self.assertEqual(got.json["status"], "imported")

    def test_selection(self):
        sid, planned = self.prepare({**card(DSC1_ARW=arw()), f"{CARD}/notes.txt": b"x"})
        items = self.items(planned)
        url = f"/api/sessions/{sid}/selection"
        self.assertEqual(self.post(url, json={"file_ids": [items["notes.txt"]["id"]]}).status_code, 400)
        with mock.patch.object(store, "check_space", side_effect=store.NoSpace("full")):
            got = self.post(url, json={"file_ids": [items["DSC1.ARW"]["id"]]})
        self.assertEqual((got.status_code, got.json), (507, {"error": "full"}))
        self.select(sid, [])
        self.assertEqual(self.put(sid, items["DSC1.ARW"]["id"], arw()).status_code, 409)

    def test_bad_input_is_4xx(self):
        good = {"path": "CARD/DCIM/a.jpg", "size": 1, "mtime_ms": 0}
        bad = [{**good, "path": p} for p in ("", "/a", "a//b", "a/../b", "a\0", "\ud800", "x" * 2000, 5)]
        bad += [{**good, "size": s} for s in (-1, 1.5, True, "1", 2**70)]
        bad += [{**good, "mtime_ms": m} for m in (None, 1.5, 2**70, -10**14)]
        for body in [{"profile_id": 1, "files": [entry]} for entry in bad] + [
                {"profile_id": 1, "files": [good, good]}, {"profile_id": True, "files": []},
                {"profile_id": 2**70, "files": []}, {"profile_id": 1, "files": {}}, {"profile_id": 1, "files": [1]}]:
            with self.subTest(body=str(body)[:80]):
                self.assertEqual(self.post("/api/sessions", json=body).status_code, 400)
        self.assertEqual(self.post("/api/sessions", json={"profile_id": 9, "files": []}).status_code, 404)
        self.assertEqual(self.post("/api/sessions", data="[" * 100000,
                                   content_type="application/json").status_code, 400)
        sid = self.create({"CARD/DCIM/a.jpg": b"abc"})
        self.assertEqual(self.client.get("/api/sessions/nope").status_code, 404)
        for url in (f"/api/sessions/{sid}/files/{2**70}/fail", f"/api/sessions/{sid}/files/999/fail"):
            self.assertEqual(self.post(url, json={"reason": "x"}).status_code, 404)
        for url in ("selection", "dates"):
            self.assertEqual(self.post(f"/api/sessions/{sid}/{url}", json={"file_ids": [[1]]}).status_code, 400)

    def test_plan_waits_for_headers(self):
        got = self.post("/api/sessions", json={"profile_id": 1, "files": [
            {"path": f"{CARD}/a.arw", "size": 10, "mtime_ms": MTIME}]})
        sid = got.json["session_id"]
        self.assertEqual(self.client.get(f"/api/sessions/{sid}/plan").status_code, 409)

    def test_large_manifest(self):
        manifest = [{"path": f"{CARD}/DSC{i:05}.ARW", "size": 100, "mtime_ms": MTIME} for i in range(5000)]
        got = self.post("/api/sessions", json={"profile_id": 1, "files": manifest})
        self.assertEqual((got.status_code, len(got.json["files"])), (201, 5000))

    def test_startup_drops_old_sessions(self):
        sid = self.create(card(DSC1_ARW=arw()))
        conn = db.connect(self.cfg.db_path)
        conn.execute("UPDATE sessions SET created_at = datetime('now', '-31 days')")
        conn.close()
        sessions.startup(self.cfg)
        self.assertEqual(self.client.get(f"/api/sessions/{sid}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
