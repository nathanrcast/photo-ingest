import unittest
from datetime import date

from photo_ingest import plan
from photo_ingest.models import DateSource, MediaInfo, Status

TZ = "Etc/GMT+7"
TODAY = date(2026, 12, 28)
MTIME = 1766778519000  # 2025-12-26 12:48:39 at UTC-7


def facts(number, name, date_=None, source=DateSource.EXIF, folder="CARD/DCIM", mtime=MTIME, manual=None):
    info = MediaInfo(date_, source) if date_ else None
    return plan.Facts(number, folder, name, mtime, info, manual)


class ClassifyTest(unittest.TestCase):
    def test_ignored(self):
        for path in ("CARD/DCIM/100MSDCF/._DSC1.ARW", "CARD/.DS_Store", "CARD/.Trashes/a.jpg",
                     "CARD/x/.Spotlight-V100/a.jpg", "CARD/.fseventsd/0000", "CARD/System Volume Information/x",
                     "CARD/Thumbs.db", "CARD/PRIVATE/M4ROOT/THMBNL/C0005T01.THM", "CARD/MISC/a.CTG",
                     "CARD/PRIVATE/AVCHD/BDMV/INDEX.BDM", "CARD/a.MPL", "CARD/a.CPI", "CARD/AVF_INFO/AVIN0001.BNP",
                     "CARD/AVF_INFO/AVIN0001.INP", "CARD/AVF_INFO/AVIN0001.INT", "CARD/a.IND",
                     "CARD/PRIVATE/SONY/SONYCARD.DAT", "CARD/AVF_INFO/x.BIN", "PRIVATE/SONY/a.BIN",
                     "CARD/x/.SONY.txt", "CARD/M4ROOT/MEDIAPRO.XML", "CARD/PRIVATE/M4ROOT/STATUS.BIN"):
            with self.subTest(path=path):
                self.assertIsNone(plan.classify(path, 10))

    def test_imported_types(self):
        for name in ("a.ARW", "a.nef", "a.CR2", "a.cr3", "a.DNG", "a.orf", "a.rw2", "a.raf", "a.JPG", "a.jpeg",
                     "a.heic", "a.MP4", "a.mov", "a.MTS", "a.AVI", "C0005M01.XML", "c0005m01.xml"):
            with self.subTest(name=name):
                self.assertEqual(plan.classify(f"CARD/DCIM/{name}", 10), (Status.PENDING, None))

    def test_unsupported(self):
        for path, size in (("CARD/notes.txt", 5), ("CARD/a.xml", 5), ("CARD/data.DAT", 5), ("CARD/a.ARW", 0),
                           ("CARD/.hidden.jpg", 5), ("CARD/a\\b.jpg", 5), ("CARD/a\n.jpg", 5)):
            with self.subTest(path=path):
                status, reason = plan.classify(path, size)
                self.assertEqual(status, Status.UNSUPPORTED)
                self.assertTrue(reason)

    def test_only_clip_thumbnails_are_ignored(self):
        self.assertIsNone(plan.classify("CARD/PRIVATE/M4ROOT/THMBNL/C0001T01.JPG", 10))
        self.assertIsNotNone(plan.classify("CARD/PRIVATE/M4ROOT/THMBNL/DSC00001.JPG", 10))
        self.assertIsNotNone(plan.classify("CARD/DCIM/100MSDCF/C0001T01.JPG", 10))

    def test_dot_named_chosen_folder_is_not_ignored(self):
        self.assertIsNotNone(plan.classify(".backup/DCIM/a.jpg", 1))

    def test_is_card(self):
        for path in ("CARD/DCIM/a.jpg", "CARD/PRIVATE/M4ROOT/a.mp4", "CARD/m4root/CLIP/a.mp4"):
            self.assertTrue(plan.is_card([path]), path)
        for path in ("DCIM/100MSDCF/a.jpg", "CARD/x/DCIM/a.jpg", "CARD/DCIM", "CARD/a.jpg"):
            self.assertFalse(plan.is_card([path]), path)


class DateTest(unittest.TestCase):
    def resolve(self, *files):
        return plan.resolve_dates(files, TZ, TODAY)

    def test_clip_xml_and_mp4_share_the_sidecar_date(self):
        got = self.resolve(facts(1, "C0005.MP4", "2025-01-02T01:00:00", DateSource.MP4),
                           facts(2, "C0005M01.XML", "2025-01-01T23:00:00", DateSource.SIDECAR))
        self.assertEqual(got[1], got[2])
        self.assertEqual((got[1].day, got[1].source), ("2025-01-01", DateSource.SIDECAR))

    def test_xml_follows_an_mp4_dated_by_mtime(self):
        got = self.resolve(facts(1, "C0005.MP4"), facts(2, "C0005M01.XML", mtime=0))
        self.assertEqual(got[2], got[1])
        self.assertEqual(got[1], plan.Dated("2025-12-26T12:48:39", DateSource.MTIME))

    def test_sidecar_of_another_folder_is_not_used(self):
        got = self.resolve(facts(1, "C0005.MP4", folder="A"),
                           facts(2, "C0005M01.XML", "2024-01-01T00:00:00", DateSource.SIDECAR, folder="B"))
        self.assertEqual(got[1].source, DateSource.MTIME)

    def test_partner_date_only_fills_a_gap(self):
        got = self.resolve(facts(1, "DSC1.ARW", "2025-05-05T10:00:00"), facts(2, "DSC1.JPG"))
        self.assertEqual(got[2], got[1])
        got = self.resolve(facts(1, "DSC1.ARW", "2025-05-05T10:00:00"), facts(2, "DSC1.JPG", "2025-05-06T10:00:00"))
        self.assertEqual(got[2].day, "2025-05-06")

    def test_held(self):
        for when, held in (("1999-12-31T23:59:59", True), ("2000-01-01T00:00:00", False),
                           ("2026-12-29T23:59:59", False), ("2026-12-30T00:00:00", True)):
            with self.subTest(when=when):
                self.assertEqual(self.resolve(facts(1, "a.arw", when))[1].held, held)
        self.assertTrue(self.resolve(facts(1, "a.arw", mtime=0))[1].held)

    def test_manual_is_final(self):
        got = self.resolve(facts(1, "a.arw", "1970-01-01T00:00:00", manual="2025-03-04"))
        self.assertEqual(got[1], plan.Dated("2025-03-04T00:00:00", DateSource.MANUAL))

    def test_mtime_is_local_across_midnight(self):
        self.assertEqual(plan.mtime_date(1767250800000, TZ), "2026-01-01T00:00:00")
        self.assertEqual(plan.mtime_date(1767250799999, TZ), "2025-12-31T23:59:59")


class NameTest(unittest.TestCase):
    def assign(self, files, taken=(), preferred=None):
        wanted = [plan.Wanted(i, folder, name, "2026-01-01") for i, (folder, name) in enumerate(files)]
        names = plan.assign_names(wanted, lambda day: {n.casefold() for n in taken}, preferred or {})
        return [names[i] for i in range(len(files))]

    def test_partners_share_a_suffix(self):
        self.assertEqual(self.assign([("a", "DSC1.ARW"), ("a", "DSC1.JPG")], ["dsc1.jpg", "DSC1-2.ARW"]),
                         ["DSC1-3.ARW", "DSC1-3.JPG"])
        self.assertEqual(self.assign([("a", "C0005.MP4"), ("a", "C0005M01.XML")], ["C0005.MP4"]),
                         ["C0005-2.MP4", "C0005-2M01.XML"])

    def test_one_name_twice_in_a_session(self):
        self.assertEqual(self.assign([("100", "DSC1.ARW"), ("101", "DSC1.ARW"), ("101", "DSC1.JPG")]),
                         ["DSC1.ARW", "DSC1-2.ARW", "DSC1-2.JPG"])

    def test_preferred_suffix_of_an_imported_partner(self):
        self.assertEqual(self.assign([("a", "DSC1.JPG")], preferred={("a", "2026-01-01", "dsc1"): 2}),
                         ["DSC1-2.JPG"])

    def test_suffix_of(self):
        for name, stored, number in (("DSC1.ARW", "dsc1.arw", 1), ("DSC1.ARW", "DSC1-12.ARW", 12),
                                     ("C0005M01.XML", "C0005-2M01.XML", 2), ("DSC1.ARW", "DSC1-1.ARW", None),
                                     ("DSC1.ARW", "DSC10.ARW", None)):
            self.assertEqual(plan.suffix_of(name, stored), number, stored)

    def test_day_folders(self):
        for folder, ok in (("2025-06-23", True), ("2025-06-23_Birthday", True), ("2025-06-23-27", True),
                           ("2025-06-231", False), ("2025-06-2", False)):
            self.assertEqual(plan.is_day_folder(folder, "2025-06-23"), ok, folder)

    def test_warning_grammar(self):
        self.assertEqual(plan.profile_warnings({"Sam": 1}), ["1 of these files was already imported for Sam."])
        self.assertEqual(plan.profile_warnings({"Sam": 84}),
                         ["84 of these files were already imported for Sam."])


if __name__ == "__main__":
    unittest.main()
