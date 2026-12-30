"""Windows junctions: every real folder is scanned once. Temp folders only."""
import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from Filing import (DuplicateFinder, FileStatsCollector, compare_tree, iter_files, iter_folders, list_folder,
                    load_snapshot, save_snapshot, snapshot_tree)


def junction(target, link):
    subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True)


@unittest.skipUnless(os.name == "nt", "junctions exist on Windows only")
class TestJunctions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="filer_junction_")
        self.links = []
        self.addCleanup(self.clean)
        self.root = self.path("root")
        self.write("root/s/a.txt")

    def clean(self):
        for link in self.links:  # first, so that nothing is deleted through a junction
            with contextlib.suppress(OSError):
                os.rmdir(link)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, rel):
        return os.path.join(self.tmp, *rel.split("/"))

    def write(self, rel):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w") as f:
            f.write(rel)

    def link(self, link, target):
        junction(self.path(target), self.path(link))
        self.links.insert(0, self.path(link))

    def found(self):
        """The files, after checking that every way of scanning agrees."""
        expected = sorted(r.path for r in iter_files(self.root))

        class Changed(FileStatsCollector):  # the older way of scanning, for subclasses
            def process_files(self, *arguments):
                return super().process_files(*arguments)

        def by_hand(folder):
            listing = list_folder(folder, root=self.root)
            return [r.path for r in listing.files] + [p for child in listing.folders for p in by_hand(child)]

        for cls in (FileStatsCollector, Changed):
            scan = cls(self.root, all_files=True, verbose=False)
            self.assertEqual(sorted(r.path for r in scan.records), expected)
        self.assertEqual(sorted(by_hand(self.root)), expected)
        snapshot = snapshot_tree(self.root)
        self.assertEqual(sorted(r.path for r in snapshot.files), expected)
        with tempfile.TemporaryDirectory() as elsewhere:
            state = os.path.join(elsewhere, "state.json")
            save_snapshot(snapshot, state)
            loaded = load_snapshot(state)
        for start in (snapshot, loaded):
            for quick in (False, True):
                result = compare_tree(start, quick=quick)
                self.assertEqual((result.changes, len(result.snapshot)), ([], len(expected)))
        return [os.path.relpath(p, self.root).replace(os.sep, "/") for p in expected]

    def test_back_to_the_parent_and_to_a_sibling(self):
        self.link("root/s/loop", "root")
        self.link("root/again", "root/s")
        self.link("root/s/self", "root/s")
        self.assertEqual(self.found(), ["s/a.txt"])
        self.assertEqual([os.path.basename(f.path) for f in iter_folders(self.root)], ["root", "s"])

    def test_one_file_is_not_its_own_duplicate(self):
        self.link("root/s/loop", "root")
        self.assertEqual(DuplicateFinder(self.root, use_cache=False, verbose=False).find(), [])

    def test_other_places_are_still_followed_but_once(self):
        self.write("other/x/b.txt")
        self.link("root/j1", "other")
        self.link("root/j2", "other")
        self.link("root/j3", "other/x")
        self.link("other/x/up", "other")
        self.link("other/home", "root")
        found = self.found()
        self.assertEqual(sorted(os.path.basename(p) for p in found), ["a.txt", "b.txt"])

    def test_to_the_folder_above_the_scanned_one(self):
        self.write("beside.txt")
        self.link("root/up", "")
        self.assertEqual(self.found(), ["s/a.txt", "up/beside.txt"])

    def test_scan_started_from_a_junction(self):
        self.link("root/s/loop", "root")
        self.link("entrance", "root")
        self.root = self.path("entrance")
        self.assertEqual(self.found(), ["s/a.txt"])

    def test_chain_between_two_other_places(self):
        self.write("x/x.txt")
        self.write("y/y.txt")
        self.link("root/x", "x")
        self.link("x/y", "y")
        self.link("y/x", "x")
        self.assertEqual(self.found(), ["s/a.txt", "x/x.txt", "x/y/y.txt"])

    def test_missing_target_does_not_stop_the_scan(self):
        os.makedirs(self.path("gone"))
        self.link("root/broken", "gone")
        os.rmdir(self.path("gone"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.found(), ["s/a.txt"])
        errors = [e for f in iter_folders(self.root) for e in f.errors]
        self.assertEqual([os.path.basename(e.path) for e in errors], ["broken"])

    def test_second_junction_takes_over_when_the_first_is_removed(self):
        self.write("other/b.txt")
        self.link("root/s/j1", "other")
        self.link("root/s/j2", "other")
        before = snapshot_tree(self.root)
        used = next(r.path for r in before.files if r.name == "b.txt")
        os.rmdir(os.path.dirname(used))
        for quick in (False, True):
            result = compare_tree(before, quick=quick)
            self.assertEqual([(c.tag, c.path != used) for c in result.changes], [("Moved", True)])

    def test_before_python_3_12(self):
        self.link("root/s/loop", "root")

        class Entry:
            def __init__(self, entry):
                self._entry = entry

            def __getattr__(self, name):
                if name == "is_junction":
                    raise AttributeError(name)
                return getattr(self._entry, name)
        real = os.scandir

        @contextlib.contextmanager
        def scandir(path):
            with real(path) as entries:
                yield map(Entry, entries)
        with mock.patch("Filing.scan.os.scandir", scandir):
            self.assertEqual([r.name for r in iter_files(self.root)], ["a.txt"])


if __name__ == "__main__":
    unittest.main()
