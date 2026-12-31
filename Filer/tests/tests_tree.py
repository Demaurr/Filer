"""Tests for snapshot_tree and compare_tree. Temp folders only."""
import os
import pickle
import random
import shutil
import tempfile
import unittest
from unittest import mock

from Filing import compare_tree, iter_files, snapshot_tree

OLD = 1_600_000_000


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="filer_tree_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)

    def path(self, rel):
        return os.path.join(self.root, *rel.split("/"))

    def write(self, rel, content=b"x", stamp=OLD):
        path = self.path(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        os.utime(path, (stamp, stamp))

    def settle(self):
        """Give every folder an old date, as in a tree nobody touched lately."""
        for folder, _, _ in os.walk(self.root):
            os.utime(folder, (OLD, OLD))

    def seen(self, result):
        return sorted((c.tag, os.path.relpath(c.path, self.root).replace(os.sep, "/")) for c in result.changes)

    def failing(self, rel, error):
        real, bad = os.scandir, self.path(rel)

        def scandir(path):
            if str(path) == bad:
                raise error
            return real(path)
        return mock.patch("os.scandir", scandir)


class TestChanges(Base):
    def build(self):
        # all sizes differ: files alike in size and times (made in one tick of the clock) cannot be told apart
        for n, rel in enumerate(("a.txt", "s/b.txt", "s/t/c.txt", "u/d.txt")):
            self.write(rel, b"x" * (20 + n))
        self.settle()
        return snapshot_tree(self.root)

    def test_nothing_changed(self):
        before = self.build()
        for quick in (False, True):
            result = compare_tree(before, quick=quick)
            self.assertEqual((result.changes, result.quick, result.complete), ([], quick, True))
            self.assertEqual((result.folders_read, result.folders_skipped), (0, 4) if quick else (4, 0))
            self.assertEqual(result.snapshot.files, before.files)

    def test_every_kind_of_change_in_both_modes(self):
        before = self.build()
        self.write("s/t/new.txt", b"brand new", OLD + 5)
        self.write("s/t/c.txt", b"edited too", OLD + 6)
        os.remove(self.path("a.txt"))
        os.rename(self.path("u/d.txt"), self.path("s/d.txt"))
        os.rename(self.path("s/b.txt"), self.path("s/renamed.txt"))
        moved = [("Moved", "s/d.txt")] + ([("Moved", "s/renamed.txt")] if os.name == "nt" else [])
        for quick in (False, True):
            seen = self.seen(compare_tree(before, quick=quick))
            for expected in [("New", "s/t/new.txt"), ("Modified", "s/t/c.txt"), ("Deleted", "a.txt")] + moved:
                self.assertIn(expected, seen)
        result = compare_tree(before, detect_moves=False)
        self.assertEqual(result.counts, {"New": 3, "Deleted": 3, "Modified": 1})

    def test_edit_in_place_needs_the_full_check(self):
        """The reason quick is not the default."""
        before = self.build()
        with open(self.path("s/b.txt"), "ab") as f:
            f.write(b"more")
        quick = compare_tree(before, quick=True)
        self.assertEqual((self.seen(quick), quick.quick), ([], True))
        self.assertEqual(self.seen(compare_tree(before)), [("Modified", "s/b.txt")])
        self.assertEqual(self.seen(compare_tree(quick.snapshot)), [("Modified", "s/b.txt")])  # not lost afterwards

    def test_removed_and_new_folders(self):
        before = self.build()
        shutil.rmtree(self.path("s"))
        self.write("n/m/x.txt", b"other")
        for quick in (False, True):
            self.assertEqual(self.seen(compare_tree(before, quick=quick)),
                             [("Deleted", "s/b.txt"), ("Deleted", "s/t/c.txt"), ("New", "n/m/x.txt")])

    def test_copies_are_new_not_moved(self):
        before = self.build()
        shutil.copy2(self.path("a.txt"), self.path("copy.txt"))
        self.assertEqual(self.seen(compare_tree(before)), [("New", "copy.txt")])

    def test_quick_equals_full_for_random_adds_removes_and_moves(self):
        rng = random.Random(5)
        folders = ["", "a", "a/b", "c", "c/d/e"]
        for n in range(60):
            self.write(f"{rng.choice(folders)}/f{n}.txt".lstrip("/"), b"z" * n, OLD + n)
        self.settle()
        state = snapshot_tree(self.root)
        for step in range(8):
            files = [r.path for r in state.files]
            for path in rng.sample(files, 6):
                if rng.random() < 0.5:
                    os.remove(path)
                else:
                    os.replace(path, self.path(f"{rng.choice(folders)}/m{step}_{os.path.basename(path)}".lstrip("/")))
            self.write(f"g{step}/n.txt", b"n" * (100 + step))
            full, quick = compare_tree(state), compare_tree(state, quick=True)
            self.assertEqual(self.seen(quick), self.seen(full))
            self.assertEqual(quick.snapshot.files, list(iter_files(self.root)))
            state = quick.snapshot


class TestSafety(Base):
    def test_recently_changed_folders_are_read_again(self):
        self.write("a.txt")  # the folder's date is now
        before = snapshot_tree(self.root)
        self.assertEqual(compare_tree(before, quick=True).folders_read, 1)

    def test_unreadable_folder_is_not_deleted(self):
        self.write("s/b.txt")
        self.write("s/t/c.txt")
        before = snapshot_tree(self.root)
        with self.failing("s", PermissionError("denied")):
            result = compare_tree(before)
        self.assertEqual((result.changes, result.complete), ([], False))
        self.assertEqual([e.kind for e in result.errors], ["permission"])
        self.assertEqual(len(result.snapshot), 2)
        os.remove(self.path("s/b.txt"))  # found once the folder can be read again, also by a quick check
        self.assertEqual(self.seen(compare_tree(result.snapshot, quick=True)), [("Deleted", "s/b.txt")])

    def test_missing_root_raises(self):
        self.write("a.txt")
        before = snapshot_tree(self.root)
        shutil.rmtree(self.root)
        for quick in (False, True):
            with self.assertRaises(FileNotFoundError):
                compare_tree(before, quick=quick)

    def test_options_are_remembered(self):
        self.write("a.jpg")
        before = snapshot_tree(self.root, kinds=["Images"], exclude=["skip*"], min_size=1)
        self.write("b.txt")
        self.write("skip.jpg")
        self.write("empty.jpg", b"")
        self.write("c.jpg", b"new")
        self.assertEqual(self.seen(compare_tree(before)), [("New", "c.jpg")])

    def test_changed_ignore_rules_force_a_full_check(self):
        self.write("s/a.txt")
        self.write("s/b.tmp")
        self.write(".filerignore", b"#none\n")
        self.settle()
        before = snapshot_tree(self.root)
        self.write(".filerignore", b"*.tmp\n", OLD + 1)
        result = compare_tree(before, quick=True)
        self.assertFalse(result.quick)
        self.assertIn(("Deleted", "s/b.tmp"), self.seen(result))

    def test_snapshot_is_not_changed_and_can_be_pickled(self):
        self.write("a.txt")
        before = pickle.loads(pickle.dumps(snapshot_tree(self.root)))
        self.write("b.txt", b"yy")
        for _ in range(2):
            self.assertEqual(self.seen(compare_tree(before)), [("New", "b.txt")])
        self.assertEqual(len(before), 1)

    def test_only_snapshots_are_accepted(self):
        with self.assertRaises(TypeError):
            compare_tree([])


if __name__ == "__main__":
    unittest.main()
