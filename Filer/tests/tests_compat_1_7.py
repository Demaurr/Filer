"""
Promises to code written for 1.7: the public names, their arguments and defaults, exception types, messages
and results stay the same, and the new scan core does no more disk work than the old one. Temp folders only.
"""
import contextlib
import importlib
import inspect
import io
import json
import os
import pickle
import shutil
import tempfile
import tracemalloc
import unittest
import warnings
from unittest import mock

import Filing
from Filing import (CacheError, DuplicateFinder, FilerError, FileStatsCollector, Gatherer, JournalError, JunkFinder,
                    MediaGatherer, NoJournalError, ScanLimitError, UnsafePathError, ensure_inside, iter_files, undo_moves)
from Filing.cli import main

GOLDEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api_1_7_1.json")


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="filer_compat_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def write(self, rel, content=b"x"):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def quiet(self, function, *args, **kwargs):
        """(result, printed text, warnings)"""
        with contextlib.redirect_stdout(io.StringIO()) as out, warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            return function(*args, **kwargs), out.getvalue(), [w for w in caught if w.category is DeprecationWarning]


class TestPublicNames(unittest.TestCase):
    def test_every_public_name_of_1_7_1_accepts_the_same_calls(self):
        with open(GOLDEN) as f:
            golden = json.load(f)
        self.assertGreater(len(golden), 100)
        for dotted, expected in golden.items():
            with self.subTest(dotted):
                parts = dotted.split(".")
                target = Filing
                if parts[1] not in Filing.__all__:
                    target = importlib.import_module(".".join(parts[:2]))
                    parts = parts[1:]
                for part in parts[1:]:
                    target = getattr(target, part)
                if not expected:
                    continue
                now = [[p.name, p.kind.name, None if p.default is p.empty else repr(p.default)]
                       for p in inspect.signature(target).parameters.values()]
                positional = [p for p in expected if p[1] == "POSITIONAL_OR_KEYWORD"]
                self.assertEqual(now[:len(positional)], positional)  # same order, so positional calls still work
                for parameter in expected:
                    self.assertIn(parameter, now)
                for parameter in now:
                    if parameter not in expected:
                        self.assertTrue(parameter[2] is not None or parameter[1].startswith("VAR"), parameter)


class TestErrors(Base):
    def test_new_exceptions_are_still_the_old_types(self):
        with self.assertRaises(ValueError) as caught:
            ensure_inside(self.root, os.path.join(self.root, "..", "x"))
        self.assertIsInstance(caught.exception, (UnsafePathError, FilerError))
        with self.assertRaises(FileNotFoundError) as caught:
            undo_moves(root_folder=self.root)
        self.assertIsInstance(caught.exception, NoJournalError)
        self.assertIn("No journal to undo", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            undo_moves()
        self.assertIsInstance(caught.exception, JournalError)
        with self.assertRaises(ValueError) as caught:
            DuplicateFinder(self.root, cache=Filing.HashCache(os.path.join(self.root, "c.json")), verbose=False).clear_cache()
        self.assertIsInstance(caught.exception, CacheError)
        self.assertIs(Filing.UnsafePathError, Filing.paths.UnsafePathError)

    def failing_calls(self, **options):
        bad = os.path.join(self.root, "no_such_folder", "report")
        self.write("a.mp3")
        self.write("b.mp3")
        collector = FileStatsCollector(self.root, verbose=False, **options)
        finder = DuplicateFinder(self.root, use_cache=False, verbose=False, **options)
        return [lambda: collector.generate_file_stats_csv(bad), lambda: collector.generate_file_stats_html(bad),
                lambda: collector.generate_summary_html(bad), lambda: finder.generate_duplicates_csv(bad)]

    def test_failed_reports_print_by_default_and_announce_the_change(self):
        for call in self.failing_calls():
            result, printed, caught = self.quiet(call)
            self.assertIsNone(result)
            self.assertIn("Error generating", printed)
            self.assertEqual(len(caught), 1)

    def test_failed_reports_raise_on_request(self):
        for call in self.failing_calls(raise_errors=True):
            with self.assertRaises(FilerError) as caught:
                self.quiet(call)
            self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_raise_errors_reaches_the_gatherers(self):
        self.write("a.mp3")
        for cls, options in ((MediaGatherer, {}), (Gatherer, {"extensions": [".mp3"]})):
            for raising in (False, True):
                gatherer = cls(self.root, verbose=False, raise_errors=raising, **options)
                with mock.patch("Filing.gatherer.plan_moves", side_effect=RuntimeError("boom")):
                    if raising:
                        with self.assertRaises(FilerError):
                            self.quiet(gatherer.gather_media)
                    else:
                        self.assertIn("boom", self.quiet(gatherer.gather_media)[1])

    def test_normal_use_gives_no_warnings(self):
        self.write("a.mp3")
        self.write("s/b.mp3")

        def everything():
            collector = FileStatsCollector(self.root, all_files=True, verbose=False)
            collector.generate_file_stats_csv(os.path.join(self.root, "r.csv"))
            collector.generate_difference_file_csv(os.path.join(self.root, "r.csv"), output_path="new")
            collector.print_summary_stats()
            DuplicateFinder(self.root, verbose=False).find()
            MediaGatherer(self.root, verbose=False).gather_media()
        self.assertEqual(self.quiet(everything)[2], [])

    def test_replacing_the_old_report_still_works_but_warns(self):
        self.write("a.mp3")
        report = os.path.join(self.root, "r.csv")
        collector = FileStatsCollector(self.root, verbose=False)
        self.assertEqual(self.quiet(collector.generate_difference_file_csv, report)[2], [])  # no older report yet
        _, printed, caught = self.quiet(collector.generate_difference_file_csv, report)
        self.assertEqual(len(caught), 1)
        self.assertIn("about to be replaced", str(caught[0].message))
        with open(report, encoding="utf-8") as f:
            self.assertIn("Tag", f.readline())


class TestDiskWorkAndMemory(Base):
    """Counts instead of seconds, so that a busy machine cannot make these fail."""

    def count(self, function):
        calls = {"scandir": 0, "stat": 0}
        real_scandir, real_stat = os.scandir, os.stat

        def scandir(*a, **k):
            calls["scandir"] += 1
            return real_scandir(*a, **k)

        def stat(*a, **k):
            calls["stat"] += 1
            return real_stat(*a, **k)
        with mock.patch("os.scandir", scandir), mock.patch("os.stat", stat):
            function()
        return calls

    def test_one_listing_per_folder_and_no_stat_per_file(self):
        for n in range(200):
            self.write(f"d{n % 10}/f{n}.txt")
        for scan in (lambda: FileStatsCollector(self.root, all_files=True, verbose=False).file_stats,
                     lambda: list(iter_files(self.root)), lambda: Filing.files_by_kind(self.root),
                     lambda: JunkFinder(self.root, verbose=False).find()):
            calls = self.count(scan)
            self.assertEqual(calls["scandir"], 11)
            self.assertLess(calls["stat"], 10)

    def test_quick_check_lists_nothing_when_nothing_changed(self):
        for n in range(50):
            self.write(f"d{n % 10}/f{n}.txt")
        for folder, _, _ in os.walk(self.root):
            os.utime(folder, (1_600_000_000, 1_600_000_000))
        before = Filing.snapshot_tree(self.root)
        self.assertEqual(self.count(lambda: Filing.compare_tree(before, quick=True))["scandir"], 0)

    def test_finished_scans_ask_the_disk_nothing(self):
        self.write("a.pdf")
        collector = FileStatsCollector(self.root, all_files=True, verbose=False)
        self.assertEqual(self.count(lambda: (collector.query(extensions=[".pdf"]), collector.summary(), collector.records,
                                             collector.file_stats)), {"scandir": 0, "stat": 0})

    def test_memory(self):
        for n in range(2000):
            self.write(f"d{n % 100}/file_number_{n}.txt")

        def held(function):
            function()
            tracemalloc.start()
            result = function()
            size = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            del result
            return size
        records, _ = held(lambda: FileStatsCollector(self.root, all_files=True, verbose=False))

        def both():
            collector = FileStatsCollector(self.root, all_files=True, verbose=False)
            collector.file_stats
            return collector
        dicts, _ = held(both)
        plain, _ = held(lambda: json.loads(json.dumps(FileStatsCollector(self.root, all_files=True, verbose=False).file_stats)))
        _, streaming = held(lambda: sum(1 for _ in iter_files(self.root)))
        self.assertLess(records, dicts * 0.6)
        self.assertLess(dicts, plain * 1.25)   # reading file_stats does not keep a second full copy
        self.assertLess(streaming, records * 0.5)


class TestLimits(Base):
    def setUp(self):
        super().setUp()
        for rel in ("a.txt", "1/b.txt", "1/2/c.txt", "1/2/3/d.txt"):
            self.write(rel)

    def test_everything_is_scanned_by_default_however_deep(self):
        self.write("/".join(["d"] * 40) + "/deep.txt")
        self.assertEqual(sum(1 for _ in iter_files(self.root)), 5)
        self.assertEqual(FileStatsCollector(self.root, all_files=True, verbose=False).total_files, 5)
        self.assertEqual(len(Filing.snapshot_tree(self.root)), 5)

    def test_max_depth(self):
        for depth, expected in ((0, 1), (1, 2), (2, 3), (3, 4), (99, 4), (None, 4)):
            self.assertEqual(sum(1 for _ in iter_files(self.root, max_depth=depth)), expected)
            self.assertEqual(len(Filing.snapshot_tree(self.root, max_depth=depth)), expected)
            self.assertEqual(FileStatsCollector(self.root, all_files=True, verbose=False, max_depth=depth).total_files, expected)

    def test_max_files_never_gives_a_partial_result(self):
        self.assertEqual(sum(1 for _ in iter_files(self.root, max_files=4)), 4)  # exactly the limit is fine
        for scan in (lambda: list(iter_files(self.root, max_files=3)), lambda: Filing.snapshot_tree(self.root, max_files=3),
                     lambda: FileStatsCollector(self.root, all_files=True, verbose=False, max_files=3),
                     lambda: MediaGatherer(self.root, all_files=True, verbose=False, max_files=3),
                     lambda: DuplicateFinder(self.root, verbose=False, max_files=3)):
            with self.assertRaises(ScanLimitError):
                scan()
        self.assertEqual(sum(1 for _ in iter_files(self.root, extensions=[".pdf"], max_files=1)), 0)  # counts matches

    def test_max_files_applies_when_comparing(self):
        before = Filing.snapshot_tree(self.root, max_files=4)
        self.write("new.txt")
        for quick in (False, True):
            with self.assertRaises(ScanLimitError):
                Filing.compare_tree(before, quick=quick)

    def test_invalid_limits(self):
        for options in ({"max_files": 0}, {"max_files": -1}, {"max_depth": -1}, {"max_depth": "2"}, {"max_files": True}):
            with self.assertRaises(ValueError):
                iter_files(self.root, **options)

    def test_subclass_with_its_own_scan_refuses_limits(self):
        class Own(FileStatsCollector):
            def process_files(self, *args, **kwargs):
                return super().process_files(*args, **kwargs)
        self.assertEqual(Own(self.root, all_files=True, verbose=False).total_files, 4)
        with self.assertRaises(ValueError):
            Own(self.root, verbose=False, max_depth=1)

    def test_command_line(self):
        def run(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                code = main(["stats", self.root, "--all-files", "--json", *args])
            return code, out.getvalue(), err.getvalue()
        self.assertEqual(json.loads(run()[1])["total_files"], 4)
        self.assertEqual(json.loads(run("--max-depth", "1")[1])["total_files"], 2)
        code, _, err = run("--max-files", "2")
        self.assertEqual(code, 1)
        self.assertIn("max_files", err)


class TestQueryAndSummary(Base):
    def test_query(self):
        for name, size in (("a.pdf", 10), ("b.dwg", 20), ("c.JPG", 30), ("noext", 40)):
            self.write(name, b"d" * size)
        c = FileStatsCollector(self.root, all_files=True, verbose=False)

        def names(*args, **kwargs):
            return sorted(r.name for r in c.query(*args, **kwargs))
        self.assertEqual(names(), ["a.pdf", "b.dwg", "c.JPG", "noext"])
        self.assertEqual(names(extensions=["PDF", ".dwg"]), ["a.pdf", "b.dwg"])
        self.assertEqual(names(kinds=["Images"], extensions=[".dwg"]), ["b.dwg", "c.JPG"])
        self.assertEqual(names(min_size=20, max_size="30B"), ["b.dwg", "c.JPG"])
        self.assertEqual(names(lambda r: r.size > 10, name_glob="*.*"), ["b.dwg", "c.JPG"])
        self.assertEqual(names(extensions=[]), [])

    def test_summary_agrees_with_the_older_method(self):
        for name in ("a.pdf", "s/b.pdf", "s/c"):
            self.write(name, name.encode())
        c = FileStatsCollector(self.root, all_files=True, verbose=False)
        s, old = c.summary(), c.get_summary_stats()
        self.assertEqual((s["total_files"], s["total_folders"], s["total_size"], s["average_size"]), old[:4])
        self.assertEqual(next(iter(s["by_extension"])), old[4])
        self.assertEqual(s["by_kind"], {"Documents": {"files": 2, "size": 12}, "Other": {"files": 1, "size": 3}})
        json.dumps(s)

    def test_empty_folder(self):
        c = FileStatsCollector(self.root, all_files=True, verbose=False)
        self.assertEqual((c.query(), c.summary()["total_files"], c.summary()["largest"]), ([], 0, None))


class TestUnusualUse(Base):
    def test_path_objects_and_trailing_separators(self):
        import pathlib
        self.write("s/a.txt")
        expected = os.path.join(self.root, "s", "a.txt")
        for root in (pathlib.Path(self.root), self.root + os.sep):
            self.assertEqual([os.path.normpath(r.path) for r in iter_files(root)], [expected])
            self.assertEqual(Filing.compare_tree(Filing.snapshot_tree(root)).changes, [])
            self.assertEqual(FileStatsCollector(root, all_files=True, verbose=False).total_files, 1)
            self.assertIsInstance(Filing.list_folder(root).path, str)

    def test_odd_names(self):
        names = ["caf\u00e9.txt", "\u65e5\u672c.pdf", "\U0001f600.dwg", ".hidden", "a.b.c", "trailing.TXT", "100%.csv", "#x!.md"]
        for name in names:
            self.write(name)
        self.assertEqual(sorted(r.name for r in iter_files(self.root)), sorted(names))
        self.assertEqual([r.to_dict() for r in iter_files(self.root)],
                         FileStatsCollector(self.root, all_files=True, verbose=False).file_stats)

    def test_links_to_a_parent_folder_do_not_loop(self):
        self.write("s/a.txt")
        try:
            os.symlink(self.root, os.path.join(self.root, "s", "loop"), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symbolic links here")
        self.assertEqual(sum(1 for _ in iter_files(self.root)), 1)

    def test_objects_made_without_init_and_old_style_assignment(self):
        bare = FileStatsCollector.__new__(FileStatsCollector)
        self.assertEqual((bare.file_stats, bare.file_types, bare.records), ([], [], ()))
        bare.file_stats = [{"File Type": ".x"}]
        self.assertEqual(bare.file_stats, [{"File Type": ".x"}])

    def test_all_errors_can_be_pickled(self):
        for error in (NoJournalError("x"), JournalError("x"), ScanLimitError("x"), UnsafePathError("x")):
            self.assertEqual((type(pickle.loads(pickle.dumps(error))), str(error)), (type(error), "x"))


if __name__ == "__main__":
    unittest.main()
