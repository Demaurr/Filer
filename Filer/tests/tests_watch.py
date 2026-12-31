"""Tests for save_snapshot, load_snapshot and watch. Temp folders only."""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

from Filing.cli import main
from Filing import notify
from Filing.notify import FolderEvents, can_notify
from Filing.watch import Watcher
from Filing import SnapshotError, compare_tree, load_snapshot, save_snapshot, snapshot_tree, watch

WATCH = sys.modules["Filing.watch"]  # the module: "Filing.watch" in mock.patch finds the function on older Pythons


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="filer_watch_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)
        self.file = os.path.join(self.tmp, "state.json")

    def write(self, rel, content=b"x"):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return path


class TestSnapshotFiles(Base):
    def test_round_trip_finds_only_later_changes(self):
        self.write("a.txt")
        self.write("s/caf\u00e9 \U0001f600.dwg")
        os.makedirs(os.path.join(self.root, "empty"))
        before = snapshot_tree(self.root)
        save_snapshot(before, self.file)
        loaded = load_snapshot(self.file)
        self.assertEqual(loaded.files, before.files)
        self.assertEqual(compare_tree(loaded).changes, [])
        self.write("s/new.txt")
        for quick in (False, True):
            self.assertEqual([c.tag for c in compare_tree(loaded, quick=quick).changes], ["New"])
        self.assertEqual(os.listdir(self.tmp).count("state.json"), 1)
        self.assertEqual(len(os.listdir(self.tmp)), 2)  # no temporary file left

    def test_scan_options_survive(self):
        self.write("a.dwg", b"12345")
        options = dict(extensions=(".dwg",), min_size="2B", name_regex=re.compile("^A", re.I), modified_after=datetime(2020, 1, 1),
                       skip_folders={"skip"}, max_depth=3, exclude="*.bak")
        save_snapshot(snapshot_tree(self.root, **options), self.file)
        self.write("b.dwg", b"12345")
        self.write("skip/ab.dwg", b"12345")
        self.write("ab.dwg", b"12345")
        self.assertEqual([os.path.basename(c.path) for c in compare_tree(load_snapshot(self.file)).changes], ["ab.dwg"])

    def test_damaged_and_foreign_files(self):
        self.write("s/a.txt")
        save_snapshot(snapshot_tree(self.root), self.file)
        with open(self.file) as f:
            good = json.load(f)

        def damaged(change):
            data = json.loads(json.dumps(good))
            change(data)
            return json.dumps(data)
        folder = next(n for n, row in enumerate(good["folders"]) if row[2])
        texts = ["", "[]", "{", "null", "[" * 100000, damaged(lambda d: d.update(version=99)), damaged(lambda d: d.pop("root")),
                 damaged(lambda d: d.update(root="relative")), damaged(lambda d: d["folders"][folder].pop()),
                 damaged(lambda d: d["folders"][folder][2][0].__setitem__(1, "5")),
                 damaged(lambda d: d["folders"][folder][2][0].__setitem__(0, "../evil.txt")),
                 damaged(lambda d: d["folders"][folder].__setitem__(0, "../elsewhere")),
                 damaged(lambda d: d["folders"][folder].__setitem__(3, [".."]))]
        for text in texts:
            with open(self.file, "w") as f:
                f.write(text)
            with self.subTest(text[:60]), self.assertRaises(SnapshotError):
                load_snapshot(self.file)
        with self.assertRaises(FileNotFoundError):
            load_snapshot(self.file + "x")

    def test_failed_save_keeps_the_old_file(self):
        self.write("a.txt")
        save_snapshot(snapshot_tree(self.root), self.file)
        with mock.patch("Filing.tree.os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            save_snapshot(snapshot_tree(self.root), self.file)
        self.assertEqual(len(load_snapshot(self.file)), 1)
        self.assertEqual(len(os.listdir(self.tmp)), 2)


class TestWatch(Base):
    poll = True  # the subclass below runs the same tests with Windows' notifications

    def setUp(self):
        super().setUp()
        self.changes, self.problems, self.woken = [], [], threading.Condition()

    def changed(self, result):
        with self.woken:
            self.changes += [(c.tag, os.path.basename(c.path)) for c in result.changes]
            self.woken.notify_all()

    def problem(self, error):
        with self.woken:
            self.problems.append(error)
            self.woken.notify_all()

    def wait_for(self, condition):
        with self.woken:
            self.assertTrue(self.woken.wait_for(condition, timeout=20), (self.changes, self.problems))

    def watch(self, **options):
        options = {"interval": 0.05, "full_interval": None, "on_error": self.problem, "poll": self.poll, **options}
        watcher = watch(self.root, self.changed, **options)
        self.addCleanup(watcher.stop)
        return watcher

    def test_new_moved_and_deleted_files(self):
        self.write("a.txt")
        self.watch()
        path = self.write("s/new.dwg", b"new")
        self.wait_for(lambda: ("New", "new.dwg") in self.changes)
        os.remove(path)
        self.wait_for(lambda: ("Deleted", "new.dwg") in self.changes)
        os.makedirs(os.path.join(self.root, "t"))
        os.rename(os.path.join(self.root, "a.txt"), os.path.join(self.root, "t", "a.txt"))
        self.wait_for(lambda: ("Moved", "a.txt") in self.changes)
        self.assertEqual(self.problems, [])

    def test_edit_in_place_is_found_by_the_full_check(self):
        path = self.write("a.txt")
        for folder in (self.root,):
            os.utime(folder, (1_600_000_000, 1_600_000_000))
        self.watch(full_interval=0.2)
        with open(path, "ab") as f:
            f.write(b"more")
        self.wait_for(lambda: ("Modified", "a.txt") in self.changes)

    def test_a_growing_file_is_followed_without_full_checks(self):
        self.watch()
        path = self.write("big.bin")
        self.wait_for(lambda: ("New", "big.bin") in self.changes)
        os.utime(self.root, (1_600_000_000, 1_600_000_000))
        time.sleep(0.2)
        with open(path, "ab") as f:
            f.write(b"more")
        self.wait_for(lambda: ("Modified", "big.bin") in self.changes)

    def test_continue_from_a_saved_snapshot(self):
        path = self.write("a.txt")
        self.write("gone.txt")
        save_snapshot(snapshot_tree(self.root, extensions=[".txt"]), self.file)
        with open(path, "ab") as f:
            f.write(b"edited while nobody watched")
        os.remove(os.path.join(self.root, "gone.txt"))
        self.write("other.dwg")
        watcher = self.watch(snapshot=load_snapshot(self.file))
        self.wait_for(lambda: len(self.changes) >= 2)
        self.assertEqual(sorted(self.changes), [("Deleted", "gone.txt"), ("Modified", "a.txt")])
        watcher.stop()
        self.assertEqual(len(watcher.snapshot), 1)

    def test_missing_folder_is_one_problem_and_no_deletions(self):
        self.write("a.txt")
        self.watch()
        away = self.root + "_away"
        for _ in range(50):  # Windows refuses while a check has the folder open
            try:
                os.rename(self.root, away)
                break
            except PermissionError:
                time.sleep(0.02)
        self.wait_for(lambda: self.problems)
        time.sleep(0.3)
        self.assertEqual((len(self.problems), type(self.problems[0]), self.changes), (1, FileNotFoundError, []))
        os.rename(away, self.root)
        self.write("b.txt")
        self.wait_for(lambda: self.changes)
        self.assertEqual(self.changes, [("New", "b.txt")])

    def test_stop_ends_everything_and_works_inside_the_callback(self):
        watcher = self.watch()
        watcher.stop()
        self.assertFalse(watcher.running)
        self.write("late.txt")
        time.sleep(0.2)
        self.assertEqual(self.changes, [])
        holder = []
        holder.append(watch(self.root, lambda result: holder[0].stop(), interval=0.05))
        self.addCleanup(holder[0].stop)
        self.write("x.txt", b"xx")
        self.assertTrue(holder[0].join(timeout=20))

    def test_errors_in_the_callback(self):
        def broken(result):
            raise RuntimeError("bug")
        with watch(self.root, broken, interval=0.05, on_error=self.problem) as watcher:
            self.write("a.txt")
            self.wait_for(lambda: self.problems)
            self.assertEqual(str(self.problems[0]), "bug")
            self.assertTrue(watcher.running)
        with mock.patch("threading.excepthook") as hook:
            watcher = watch(self.root, broken, interval=0.05)
            self.write("b.txt", b"bb")
            self.assertTrue(watcher.join(timeout=20))
            hook.assert_called_once()

    def test_wrong_arguments(self):
        snapshot = snapshot_tree(self.root)
        for arguments in (dict(interval=0), dict(full_interval=0), dict(snapshot=snapshot, extensions=[".x"])):
            with self.assertRaises(ValueError):
                watch(self.root, print, **arguments)
        with self.assertRaises(ValueError):
            watch(self.tmp, print, snapshot=snapshot)
        with self.assertRaises(TypeError):
            watch(self.root, None)
        with self.assertRaises(FileNotFoundError):
            watch(self.root + "x", print)


@unittest.skipUnless(os.name == "nt", "change notifications are used on Windows only")
class TestNotifications(TestWatch):
    poll = False

    def setUp(self):
        super().setUp()
        if not can_notify(self.root):
            self.skipTest("the temporary folder is not on a local drive")

    def age(self, *folders):
        for folder in folders:
            os.utime(folder, (1_600_000_000, 1_600_000_000))

    def test_edit_in_place_needs_no_full_check(self):
        path = self.write("s/deep/a.txt")
        watcher = self.watch()
        self.assertTrue(watcher.notified)
        with open(path, "ab") as f:
            f.write(b"more")
        self.wait_for(lambda: ("Modified", "a.txt") in self.changes)

    def test_nothing_is_read_while_nothing_happens(self):
        self.write("s/a.txt")
        self.age(os.path.join(self.root, "s"), self.root)
        time.sleep(0.2)
        self.watch()
        time.sleep(0.5)
        with mock.patch.object(WATCH, "_run") as run:
            time.sleep(0.5)
            run.assert_not_called()

    def test_only_the_changed_folder_is_read(self):
        for n in range(30):
            self.write(f"f{n}/a.txt")
            self.age(os.path.join(self.root, f"f{n}"))
        self.age(self.root)
        results = []
        with watch(self.root, results.append, interval=0.05, full_interval=None):
            time.sleep(0.5)
            self.write("f7/new.dwg")
            deadline = time.monotonic() + 20
            while not results and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertEqual([c.path for c in results[0].changes], [os.path.join(self.root, "f7", "new.dwg")])
        self.assertLess(results[0].folders_read, 4)

    def test_folder_with_contents_moved_in_and_replaced(self):
        # different sizes: files alike in size and times (both made in one tick of the clock) count as one moved file
        for place, size in (("one", 10), ("two", 20)):
            os.makedirs(os.path.join(self.tmp, place, "deep"))
            with open(os.path.join(self.tmp, place, "deep", place + ".txt"), "w") as f:
                f.write("x" * size)
        self.watch()
        inside = os.path.join(self.root, "in")
        os.rename(os.path.join(self.tmp, "one"), inside)
        self.wait_for(lambda: ("New", "one.txt") in self.changes)
        os.rename(inside, os.path.join(self.tmp, "away"))
        os.rename(os.path.join(self.tmp, "two"), inside)
        self.wait_for(lambda: {("New", "two.txt"), ("Deleted", "one.txt")} <= set(self.changes))

    def test_lost_events_are_made_up_for(self):
        path = self.write("a.txt")
        real = FolderEvents.read
        lose = threading.Event()

        def read(events):
            found, lost = real(events)
            if lose.is_set() and found:
                lose.clear()
                return [], True
            return found, lost
        with mock.patch.object(FolderEvents, "read", read):
            self.watch()
            time.sleep(0.3)
            lose.set()
            with open(path, "ab") as f:
                f.write(b"more")
            self.wait_for(lambda: ("Modified", "a.txt") in self.changes)

    def test_many_files_at_once(self):
        self.watch()
        for n in range(3000):
            self.write(f"d{n % 50}/file with a rather long name {n}.txt")
        self.wait_for(lambda: len({c for c in self.changes if c[0] == "New"}) == 3000)

    def test_behind_a_junction(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        path = os.path.join(other, "b.txt")
        with open(path, "w") as f:
            f.write("b")
        link = os.path.join(self.root, "link")
        subprocess.run(["cmd", "/c", "mklink", "/J", link, other], check=True, capture_output=True)
        self.addCleanup(os.rmdir, link)
        watcher = self.watch()
        time.sleep(0.5)
        self.assertTrue(watcher.notified)
        with open(path, "a") as f:
            f.write("more")
        self.wait_for(lambda: ("Modified", "b.txt") in self.changes)

    def test_started_by_a_thread_that_ends(self):
        path = self.write("a.txt")
        starter = threading.Thread(target=self.watch)
        starter.start()
        starter.join()
        time.sleep(0.5)
        with open(path, "ab") as f:
            f.write(b"more")
        self.wait_for(lambda: ("Modified", "a.txt") in self.changes)

    def test_no_handle_is_left(self):
        self.watch().stop()
        os.rename(self.tmp, self.tmp + "x")  # Windows refuses while anything below is open
        os.rename(self.tmp + "x", self.tmp)

    def test_usb_disks_are_checked_so_that_they_can_be_ejected(self):
        self.assertFalse(notify._on_usb("no such drive"))

        def usb(handle, code, query, length, answer, size, returned, overlapped):  # what Windows says of a USB disk
            answer[28:32] = (7).to_bytes(4, "little")
            returned._obj.value = 40
            return True
        with mock.patch.object(notify, "_device_control", usb):
            self.assertFalse(can_notify(self.root))
            self.assertFalse(self.watch().notified)
        with mock.patch.object(notify, "_device_control", return_value=False):  # a drive that does not answer
            self.assertTrue(can_notify(self.root))

    def test_drives_without_notifications_are_checked(self):
        with mock.patch.object(WATCH, "can_notify", return_value=False):
            watcher = self.watch()
            self.assertFalse(watcher.notified)
            self.write("new.txt")
            self.wait_for(lambda: ("New", "new.txt") in self.changes)


class TestCommand(Base):
    def run_command(self, action, expected, *arguments):
        """Run `filer watch`, do `action` once it is watching, and press Ctrl+C when `expected` is printed."""
        out, err, done = io.StringIO(), io.StringIO(), []

        def join(watcher, timeout=None):
            if not done:
                done.append(action())
            deadline = time.monotonic() + 20
            while expected not in out.getvalue() + err.getvalue() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise KeyboardInterrupt
        with mock.patch.object(Watcher, "join", join), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["watch", self.root, "--interval", "0.05", *arguments])
        return code, out.getvalue(), err.getvalue()

    def test_reports_any_file_type(self):
        code, out, err = self.run_command(lambda: self.write("s/plan.dwg"), "plan.dwg")
        self.assertEqual((code, out.split()[0]), (0, "New"))
        self.assertIn("Watching 0 file(s)", err)

    def test_json_lines_and_extensions(self):
        path = self.write("a.pdf")

        os.makedirs(os.path.join(self.root, "sub"))

        def move():
            self.write("ignored.txt")
            os.rename(path, os.path.join(self.root, "sub", "a.pdf"))
        code, out, _ = self.run_command(move, "a.pdf", "--json", "--ext", "pdf", "--quiet")
        self.assertEqual([json.loads(line) for line in out.splitlines()],
                         [{"tag": "Moved", "path": os.path.join(self.root, "sub", "a.pdf"), "old_path": path}])
        self.assertEqual(code, 0)

    def test_wrong_use(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["watch", self.root + "x"]), 1)
            self.assertEqual(main(["watch", self.root, "--interval", "0"]), 1)
        self.assertIn("interval", err.getvalue())


if __name__ == "__main__":
    unittest.main()
