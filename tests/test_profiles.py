import os
import unittest

from photo_ingest import db, profiles
from tests import HEADERS, client_for, temp_config


class Base(unittest.TestCase):
    def setUp(self):
        self.cfg = temp_config(self)
        self.lib = self.cfg.library
        self.outside = self.lib.parent / "library2"
        (self.outside / "sub").mkdir(parents=True)
        for rel in ("Photos/Sam", "Kids", "immich_uploads/x", "jpgs/2026", ".photo-ingest"):
            (self.lib / rel).mkdir(parents=True)
        (self.lib / "file.txt").write_text("x")
        (self.lib / "out").symlink_to(self.outside)
        (self.lib / "alias").symlink_to(self.lib / "Photos")
        (self.lib / "sneaky").symlink_to(self.lib / "immich_uploads")
        self.c = client_for(self.cfg)

    def add(self, name, folder):
        return self.c.post("/api/profiles", json={"name": name, "folder": folder}, headers=HEADERS)

    def patch_profile(self, pid, body):
        return self.c.patch(f"/api/profiles/{pid}", json=body, headers=HEADERS)

    def mkdir(self, path):
        return self.c.post("/api/folders", json={"path": path}, headers=HEADERS)

    def listing(self, path=None):
        return self.c.get("/api/folders", query_string={} if path is None else {"path": path})

    def all(self):
        return self.c.get("/api/profiles").get_json()["profiles"]


class ResolveTest(Base):
    def test_inside(self):
        self.assertEqual(profiles.resolve_folder(self.lib, "Photos//./Sam/"), self.lib / "Photos/Sam")
        self.assertEqual(profiles.resolve_folder(self.lib, "alias"), self.lib / "Photos")
        self.assertEqual(profiles.resolve_folder(self.lib, "Photos/new"), self.lib / "Photos/new")

    def test_refused(self):
        for rel in ("", ".", "..", "Photos/..", "../library2", "../library2/sub", "Photos/../../library2",
                    str(self.outside), str(self.lib / "Photos"), "/etc", "out", "out/sub", "immich_uploads",
                    "Immich_Uploads/x", "sneaky/x", ".photo-ingest", "Photos/.Photo-Ingest", "a\0b", "a\ud800", None, 3):
            with self.subTest(rel=rel), self.assertRaises(ValueError):
                profiles.resolve_folder(self.lib, rel)


class ProfileTest(Base):
    def test_create_and_list(self):
        r = self.add("  Alex ", "alias/")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.get_json(), {"id": 1, "name": "Alex", "folder": "Photos", "missing": False,
                                        "warning": None})
        self.assertEqual(self.add("Sam", "Photos/Sam").status_code, 201)
        self.assertIn("If Immich indexes", self.add("J", "jpgs/2026").get_json()["warning"])
        self.assertEqual([p["name"] for p in self.all()], ["Alex", "Sam", "J"])

    def test_bad_folders(self):
        for folder in ("", "..", "../library2", str(self.outside), "out", "immich_uploads/x", "sneaky",
                       ".photo-ingest", "nope", "file.txt", "x" * 5000):
            with self.subTest(folder=folder[:20]):
                self.assertEqual(self.add("A", folder).status_code, 400)
        self.assertEqual(self.all(), [])

    def test_duplicates(self):
        self.assertEqual(self.add("Éva", "Photos").status_code, 201)
        self.assertEqual(self.add("éVA", "Kids").status_code, 409)
        for folder in ("Photos", "alias", "Kids/../Photos/"):
            self.assertEqual(self.add("Other", folder).status_code, 409)
        other = self.add("Other", "Kids").get_json()["id"]
        self.assertEqual(self.patch_profile(other, {"name": "ÉVA"}).status_code, 409)
        self.assertEqual(self.patch_profile(other, {"folder": "alias"}).status_code, 409)
        self.assertEqual(self.patch_profile(other, {"name": "OTHER", "folder": "Kids"}).status_code, 200)

    def test_bad_requests(self):
        pid = self.add("A", "Kids").get_json()["id"]
        bodies = (None, [], "x", {}, {"name": "B"}, {"folder": "Photos"}, {"name": 1, "folder": "Photos"},
                  {"name": "B", "folder": None}, {"name": " ", "folder": "Photos"},
                  {"name": "n" * 41, "folder": "Photos"}, {"name": "a\nb", "folder": "Photos"},
                  {"name": "a\ud800", "folder": "Photos"})
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(self.c.post("/api/profiles", json=body, headers=HEADERS).status_code, 400)
        for body in (None, [], {}, {"name": None}, {"folder": 2}, {"folder": "out"}):
            with self.subTest(patch=body):
                self.assertEqual(self.patch_profile(pid, body).status_code, 400)
        for raw in ("{", "[" * 100000):
            r = self.c.post("/api/profiles", data=raw, content_type="application/json", headers=HEADERS)
            self.assertEqual(r.status_code, 400)
        self.assertEqual(self.patch_profile(99, {"name": "B"}).status_code, 404)
        self.assertEqual(self.patch_profile(10**30, {"name": "B"}).status_code, 404)

    def test_change_folder_keeps_ledger_and_delete_keeps_files(self):
        pid = self.add("A", "Kids").get_json()["id"]
        photo = self.lib / "Kids/a.arw"
        photo.write_bytes(b"raw")
        conn = db.connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO ledger(profile_id, content_id, name, size, mtime_ms, dest) "
                     "VALUES (?, 'c', 'a.arw', 3, 0, 'Kids/a.arw')", (pid,))
        count = lambda: conn.execute("SELECT count(*) FROM ledger").fetchone()[0]
        self.assertEqual(self.patch_profile(pid, {"folder": "Photos"}).get_json()["folder"], "Photos")
        self.assertEqual(count(), 1)
        self.assertEqual(self.patch_profile(pid, {"folder": "Kids"}).status_code, 200)
        self.assertEqual(self.c.delete(f"/api/profiles/{pid}", headers=HEADERS).status_code, 204)
        self.assertEqual(self.c.delete(f"/api/profiles/{pid}", headers=HEADERS).status_code, 404)
        self.assertEqual((self.all(), count()), ([], 0))
        self.assertEqual(photo.read_bytes(), b"raw")

    def test_missing(self):
        pid = self.add("A", "Kids").get_json()["id"]
        (self.lib / "Kids").rmdir()
        self.assertTrue(self.all()[0]["missing"])
        self.assertEqual(self.patch_profile(pid, {"name": "B"}).status_code, 200)
        (self.lib / "Kids").symlink_to(self.outside)
        self.assertTrue(self.all()[0]["missing"])


class FolderTest(Base):
    def test_list(self):
        for name in ("b10", "B2", "a", ".hidden"):
            (self.lib / "Kids" / name).mkdir()
        (self.lib / "Kids/f").write_text("x")
        self.assertEqual(self.listing("Kids").get_json(), {
            "path": "Kids", "parent": "",
            "folders": [{"name": n, "path": f"Kids/{n}"} for n in ("a", "B2", "b10")]})
        root = self.listing().get_json()
        self.assertIsNone(root["parent"])
        self.assertEqual([f["name"] for f in root["folders"]], ["alias", "jpgs", "Kids", "Photos"])
        self.assertEqual(self.listing("Photos/Sam").get_json()["parent"], "Photos")

    def test_list_errors(self):
        for path, status in (("..", 400), ("out", 400), ("/", 400), ("immich_uploads", 400),
                             ("nope", 404), ("file.txt", 404), ("x" * 5000, 400)):
            with self.subTest(path=path[:20]):
                self.assertEqual(self.listing(path).status_code, status)

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_permission_error(self):
        locked = self.lib / "Kids"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        self.assertEqual(self.listing("Kids").status_code, 403)
        self.assertEqual(self.mkdir("Kids/new").status_code, 403)

    def test_create(self):
        r = self.mkdir("alias/New")
        self.assertEqual((r.status_code, r.get_json()), (201, {"path": "Photos/New"}))
        self.assertTrue((self.lib / "Photos/New").is_dir())
        self.assertEqual(self.mkdir("Top").status_code, 201)
        self.assertEqual(self.mkdir("Top").status_code, 409)
        self.assertEqual(self.mkdir("file.txt").status_code, 409)

    def test_create_refused(self):
        for path in ("", "/abs", "Kids/", ".x", "Kids/..", "Kids/.", "a\\b", "a\tb", "a\0b", "a\ud800",
                     "../evil", "out/evil", "no/child", "file.txt/child", "immich_uploads", "Kids/Immich_Uploads",
                     "immich_uploads/new", "x" * 300):
            with self.subTest(path=path[:20]):
                self.assertEqual(self.mkdir(path).status_code, 400)
        for body in ({}, {"path": 1}, []):
            self.assertEqual(self.c.post("/api/folders", json=body, headers=HEADERS).status_code, 400)
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["sub"])


class SeedTest(unittest.TestCase):
    def names(self, cfg):
        return [p["name"] for p in client_for(cfg).get("/api/profiles").get_json()["profiles"]]

    def test_seeds_once(self):
        cfg = temp_config(self, seed_name="Alex", seed_folder="Photos")
        (cfg.library / "Photos").mkdir()
        self.assertEqual(self.names(cfg), ["Alex"])
        self.assertEqual(client_for(cfg).delete("/api/profiles/1", headers=HEADERS).status_code, 204)
        self.assertEqual(self.names(cfg), [])

    def test_missing_folder_retries_later(self):
        cfg = temp_config(self, seed_name="Alex", seed_folder="Photos")
        with self.assertLogs("photo_ingest.profiles", "WARNING"):
            self.assertEqual(self.names(cfg), [])
        (cfg.library / "Photos").mkdir()
        self.assertEqual(self.names(cfg), ["Alex"])

    def test_bad_or_empty_seed(self):
        cfg = temp_config(self, seed_name="Alex", seed_folder="..")
        with self.assertLogs("photo_ingest.profiles", "WARNING"):
            self.assertEqual(self.names(cfg), [])
        self.assertEqual(self.names(temp_config(self, seed_folder="Photos")), [])


if __name__ == "__main__":
    unittest.main()
