"""Tests for Filing.scan (records, streaming, single folders, errors, groups) and the lazy file_stats. Temp folders only."""
import json
import os
import pickle
import shutil
import tempfile
import unittest
from unittest import mock

from Filing import (FileStatsCollector, DuplicateFinder, FileFilter, FileRecord, MediaGatherer, Organizer,
                    compare_snapshots, files_by_kind, iter_files, iter_folders, list_folder)

STAMP = 1_600_000_000_123_456_700
KEYS = ['File Name', 'File Type', 'File Size (Bytes)', 'File Size (Human Readable)', 'Creation Date',
        'Modification Date', 'Source Folder']


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="filer_scan_api_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def write(self, rel, content=b"x", ns=STAMP):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        os.utime(path, ns=(ns, ns))
        return path

    def names(self, records):
        return sorted(r.name for r in records)

    def failing(self, folder, error):
        real = os.scandir

        def scandir(path):
            if os.path.basename(str(path)) == folder:
                raise error
            return real(path)
        return mock.patch("os.scandir", scandir)


class TestRecords(Base):
    def test_exact_numbers_and_derived_values(self):
        path = self.write("a/Photo.JPG", b"12345")
        record, = iter_files(self.root)
        self.assertEqual((record.size, record.mtime_ns, record.path), (5, os.stat(path).st_mtime_ns, path))
        self.assertEqual((record.extension, record.kind), (".jpg", "Images"))

    def test_to_dict_equals_the_classic_record(self):
        path = self.write("a/Photo.JPG", b"12345")
        record, = iter_files(self.root)
        self.assertEqual(record.to_dict(), FileStatsCollector.get_file_stats(path)[0])
        self.assertEqual(list(record.to_dict()), KEYS)

    def test_dates_next_to_a_second_boundary_match_os_stat(self):
        for ns in (999_999_900, 999_999_500, 999_999_400, 0, 100):
            path = self.write("f.txt", ns=1_600_000_000 * 10 ** 9 + ns)
            self.assertEqual(list_folder(self.root).files[0].to_dict(), FileStatsCollector.get_file_stats(path)[0])

    def test_works_where_dict_records_work(self):
        self.write("a/p.jpg", b"123")
        record, = iter_files(self.root)
        self.assertTrue(FileFilter(min_size=3, name_glob="*.jpg").matches(record))
        self.assertEqual(Organizer("{type}/{source}").relative_path(record), os.path.join("Images", "a", "p.jpg"))
        later = FileRecord(record.folder, record.name, record.size, record.mtime_ns + 100, record.created_ns)
        self.assertEqual([c.tag for c in compare_snapshots([record], [later])], ["Modified"])  # less than a second
        self.assertEqual([c.tag for c in compare_snapshots([record.to_dict()], [record])], ["Same"])

    def test_pickle_equality_and_unknown_key(self):
        self.write("a.txt")
        record, = iter_files(self.root)
        copy = pickle.loads(pickle.dumps(record))
        self.assertEqual(copy, record)
        self.assertEqual(len({copy, record}), 1)
        with self.assertRaises(KeyError):
            record["nope"]

    def test_from_dict(self):
        self.write("a.txt")
        record, = iter_files(self.root)
        self.assertEqual(FileRecord.from_dict(record.to_dict()).to_dict(), record.to_dict())
        self.assertEqual(FileRecord.from_dict(record).mtime_ns, record.mtime_ns)


class TestStreaming(Base):
    def test_folders_are_read_only_when_needed(self):
        self.write("a.txt")
        for n in range(10):
            self.write(f"d{n}/f.txt")
        calls, real = [], os.scandir
        with mock.patch("os.scandir", lambda p: calls.append(p) or real(p)):
            files = iter_files(self.root)
            self.assertEqual(calls, [])
            next(files)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(list(files)), 10)
        self.assertEqual(len(calls), 11)

    def test_same_files_and_order_as_the_collector(self):
        for n in range(30):
            self.write(f"d{n % 4}/s{n % 3}/f{n}.txt", b"d" * n)
        self.write(".filerignore", b"s1/\n")
        for options in ({}, {"min_size": 5}, {"skip_folders": ["d2"]}, {"exclude": ["f1*"]}, {"ignore_file": False},
                        {"skip_folders": [os.path.join(self.root, "d1", "s2")]}, {"name_glob": "*2.txt"}):
            classic = FileStatsCollector(self.root, all_files=True, verbose=False, **options).file_stats
            self.assertEqual([r.to_dict() for r in iter_files(self.root, **options)], classic, options)

    def test_extensions_and_kinds(self):
        for name in ("a.jpg", "b.MP4", "c.txt", "d.pdf"):
            self.write(name)
        self.assertEqual(self.names(iter_files(self.root, extensions=["JPG", ".txt"])), ["a.jpg", "c.txt"])
        self.assertEqual(self.names(iter_files(self.root, kinds="Videos")), ["b.MP4"])
        self.assertEqual(self.names(iter_files(self.root, kinds=["Images"], extensions="pdf")), ["a.jpg", "d.pdf"])
        self.assertEqual(self.names(iter_files(self.root, extensions=[])), [])
        with self.assertRaises(ValueError):
            iter_files(self.root, kinds=["Movies"])

    def test_missing_root_raises_at_once(self):
        with self.assertRaises(FileNotFoundError):
            iter_files(os.path.join(self.root, "nope"))

    def test_progress(self):
        self.write("a/b.txt")
        seen = []
        list(iter_files(self.root, progress=lambda *a: seen.append(a)))
        self.assertEqual(seen[-1], ("Finding folders", 2, 2))


class TestListFolder(Base):
    def test_one_folder_only(self):
        self.write("a.txt")
        self.write("sub/b.txt")
        listing = list_folder(self.root)
        self.assertEqual(self.names(listing.files), ["a.txt"])
        self.assertEqual(listing.folders, [os.path.join(self.root, "sub")])
        self.assertTrue(listing.complete)

    def test_root_gives_the_same_files_as_the_whole_scan(self):
        self.write(".filerignore", b"/sub/x.txt\n")
        self.write("sub/x.txt")
        self.write("sub/y.txt")
        sub = os.path.join(self.root, "sub")
        self.assertEqual(self.names(list_folder(sub, root=self.root).files), ["y.txt"])
        self.assertEqual(self.names(list_folder(sub).files), ["x.txt", "y.txt"])
        with self.assertRaises(ValueError):
            list_folder(os.path.dirname(self.root), root=self.root)

    def test_gone_folder_is_a_result_not_an_exception(self):
        gone = os.path.join(self.root, "gone")
        for options in ({}, {"root": self.root}):
            listing = list_folder(gone, **options)
            self.assertFalse(listing.complete)
            self.assertEqual([e.kind for e in listing.errors], ["missing"])


class TestErrors(Base):
    def test_unreadable_folder_is_returned_and_nothing_is_printed(self):
        self.write("ok/a.txt")
        self.write("locked/b.txt")
        errors = []
        with self.failing("locked", PermissionError("denied")), mock.patch("builtins.print") as printed:
            self.assertEqual(self.names(iter_files(self.root, on_error=errors.append)), ["a.txt"])
            incomplete = [f.path for f in iter_folders(self.root) if not f.complete]
        printed.assert_not_called()
        locked = os.path.join(self.root, "locked")
        self.assertEqual([(e.path, e.kind) for e in errors], [(locked, "permission")])
        self.assertEqual(incomplete, [locked])

    def test_collector_keeps_scan_errors(self):
        self.write("locked/b.txt")
        with self.failing("locked", PermissionError("denied")), mock.patch("builtins.print") as printed:
            collector = FileStatsCollector(self.root, all_files=True, verbose=False)
        printed.assert_not_called()  # quiet, as before
        self.assertEqual([e.kind for e in collector.scan_errors], ["permission"])

    def test_one_bad_file_does_not_hide_the_others(self):
        class Entry:
            def __init__(self, name, bad):
                self.name, self.path, self.bad = name, os.path.join("r", name), bad

            def is_dir(self, follow_symlinks=True):
                return False

            def is_file(self):
                return True

            def stat(self):
                if self.bad:
                    raise FileNotFoundError("vanished")
                return os.stat(__file__)

        listing = mock.MagicMock()
        listing.__enter__.return_value = iter([Entry("a", False), Entry("b", True), Entry("c", False)])
        with mock.patch("os.scandir", return_value=listing):
            result = list_folder(self.root)
        self.assertEqual(self.names(result.files), ["a", "c"])
        self.assertEqual([(e.kind, os.path.basename(e.path)) for e in result.errors], [("missing", "b")])


class TestGroups(Base):
    def test_one_walk_serves_all_groups(self):
        for name in ("v/a.mp4", "v/b.jpg", "c.png", "d.txt"):
            self.write(name)
        calls, real = [], os.scandir
        with mock.patch("os.scandir", lambda p: calls.append(p) or real(p)):
            groups = files_by_kind(self.root, ["Videos", "Images"])
        self.assertEqual(len(calls), 2)
        self.assertEqual({k: self.names(v) for k, v in groups.items()}, {"Videos": ["a.mp4"], "Images": ["b.jpg", "c.png"]})

    def test_every_file_is_grouped_by_default(self):
        names = ("a.mp4", "b.jpg", "c.pdf", "d.zip", "e.py", "f.dwg", "noext", "g.mp3")
        for name in names:
            self.write(name)
        groups = {k: self.names(v) for k, v in files_by_kind(self.root).items()}
        self.assertEqual(sorted(n for v in groups.values() for n in v), sorted(names))
        self.assertEqual((groups["Other"], groups["Documents"]), (["f.dwg", "noext"], ["c.pdf"]))

    def test_extensions_and_kinds_as_groups(self):
        for name in ("a.PDF", "b.dwg", "c.jpg", "d.tar.gz", "e.txt", "f.xyz"):
            self.write(name)
        groups = files_by_kind(self.root, ["Other", ".pdf", ".dwg", ".tar.gz", "Images"])
        self.assertEqual({k: self.names(v) for k, v in groups.items()},
                         {"Other": ["f.xyz"], ".pdf": ["a.PDF"], ".dwg": ["b.dwg"], ".tar.gz": ["d.tar.gz"], "Images": ["c.jpg"]})
        self.assertEqual(self.names(files_by_kind(self.root, ".dwg")[".dwg"]), ["b.dwg"])
        with self.assertRaises(ValueError):
            files_by_kind(self.root, ["Movies"])

    def test_own_groups(self):
        self.write("a.txt")
        groups = files_by_kind(self.root, {"Text": ["txt"], "None": [".zzz"]})
        self.assertEqual({k: self.names(v) for k, v in groups.items()}, {"Text": ["a.txt"], "None": []})


class TestCollectorCompatibility(Base):
    def test_file_stats_are_real_dicts_in_a_real_list(self):
        self.write("a.mp3")
        collector = FileStatsCollector(self.root, verbose=False)
        self.assertIs(type(collector.file_stats), list)
        self.assertIs(type(collector.file_stats[0]), dict)
        self.assertEqual(list(json.loads(json.dumps(collector.file_stats))[0]), KEYS)
        self.assertIs(collector.file_stats, collector.file_stats)
        self.assertEqual((collector.total_files, collector.file_types), (1, [".mp3"]))

    def test_changes_to_file_stats_stick(self):
        self.write("a.mp3")
        collector = FileStatsCollector(self.root, verbose=False)
        collector.file_stats[0]["Extra"] = 1
        self.assertEqual(collector.file_stats[0]["Extra"], 1)
        collector.file_stats = []
        self.assertEqual(collector.file_stats, [])
        self.assertEqual(len(collector.records), 1)

    def test_records_stay_exact_after_file_stats_was_read_and_changed(self):
        for name in ("a.mp3", "b.mp3", "s/c.mp3"):
            self.write(name)
        collector = FileStatsCollector(self.root, verbose=False)
        before = collector.records
        self.assertEqual([r.to_dict() for r in before], collector.file_stats)
        collector.file_stats.clear()
        self.assertEqual(collector.records, before)
        self.assertEqual(collector.file_types, [".mp3"] * 3)

    def test_dicts_are_not_made_until_read(self):
        self.write("a.mp3")
        self.write("b.mp3")
        with mock.patch.object(FileRecord, "to_dict", side_effect=AssertionError("made too early")):
            self.assertEqual(FileStatsCollector(self.root, verbose=False).total_files, 2)
            finder = DuplicateFinder(self.root, use_cache=False, verbose=False)
            self.assertEqual(len(finder.find()), 1)
        self.assertIs(type(finder.files[0]), dict)

    def test_subclasses_that_replace_formatting_or_scanning(self):
        self.write("a.mp3")

        class Formatting(FileStatsCollector):
            @staticmethod
            def format_size(size):
                return "tiny"

        class Scanning(FileStatsCollector):
            def _gather_file_stats(self):
                return [{**s, "Extra": 1} for s in super()._gather_file_stats()]

        self.assertEqual(Formatting(self.root, verbose=False).file_stats[0]["File Size (Human Readable)"], "tiny")
        scanning = Scanning(self.root, verbose=False)
        self.assertEqual((scanning.file_stats[0]["Extra"], scanning.total_files, scanning.file_types), (1, 1, [".mp3"]))

    def test_collector_and_gatherer_pickle(self):
        self.write("a.mp3")
        for cls in (FileStatsCollector, MediaGatherer):
            copy = pickle.loads(pickle.dumps(cls(self.root, verbose=False)))
            self.assertEqual(copy.file_stats[0]["File Name"], "a.mp3")


class NewPictureTypes(unittest.TestCase):
    def test_kinds_know_them_but_organising_stays_as_in_1_7(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("a.jfif", "b.AVIF", "c.apng", "d.jpg", "e.dwg"):
                open(os.path.join(root, name), "w").close()
            groups = files_by_kind(root)
            self.assertEqual((len(groups["Images"]), [r.name for r in groups["Other"]]), (4, ["e.dwg"]))
            records = list(iter_files(root, kinds="Images"))
            self.assertEqual((len(records), {r.kind for r in records}), (4, {"Images"}))
            places = {r.name: os.path.dirname(Organizer("type").relative_path(r)) for r in records}
            self.assertEqual(places, {"a.jfif": "Other", "b.AVIF": "Other", "c.apng": "Other", "d.jpg": "Images"})


if __name__ == "__main__":
    unittest.main()
