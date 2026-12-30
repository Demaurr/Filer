"""
Be told when files in a folder tree change.

    from Filing import watch

    def changed(result):                          # a TreeComparison, see Filing.tree
        for change in result.changes:
            print(change.tag, change.path)        # New, Modified, Deleted, Moved

    with watch(r"D:\\Work", changed, extensions=[".pdf", ".dwg"]) as watcher:
        watcher.join()                            # or do something else; stop() ends it

On local Windows drives, Windows says which folders changed, and only those are read: an idle folder tree costs
almost nothing, and files edited in place are found as fast as new ones. No extra packages are needed.

Elsewhere (network and removable drives, Linux, macOS, or poll=True) it looks at the disk repeatedly. Quick checks
find new, deleted and moved files within `interval` seconds. Files edited in place do not change their folder's
date, so they are found by the full check made every `full_interval` seconds (sooner in folders where something
just changed).

Watching only reads; it never changes a file.
"""
from __future__ import annotations

import os
import threading
import time

from Filing.compare import TAG_MODIFIED, TAG_MOVED, TAG_NEW
from Filing.notify import APPEARED, FolderEvents, can_notify
from Filing.tree import CHECK, READ, TreeSnapshot, _key, _run, snapshot_tree

__all__ = ["Watcher", "watch"]

_BUSY_SECONDS = 10  # a folder with a change is read at every check for this long: a file may still be growing
_COLLECT_SECONDS = 0.25  # how often events are taken from Windows, so that its buffer does not fill up


class _Signals:
    """
    Knows which folders may have changed: from Windows' notifications where they work. Places without them
    (`unwatched`) must be checked by looking. Followed junctions are places of their own, as Windows does not
    report what happens behind them.
    """

    def __init__(self, root, poll):
        self._root, self._poll = root, poll
        self._events = {}       # place key -> (path, FolderEvents)
        self.unwatched = set()  # place keys
        self._reread, self._modes, self._lost = set(), {}, False
        self.follow([root])
        self._modes.clear()     # the first scan comes after this, so nothing was missed

    @property
    def active(self):
        return bool(self._events)

    def follow(self, places):
        """Watch these paths (root and followed junctions) and no others."""
        wanted = {_key(path): path for path in places}
        for key in [key for key in self._events if key not in wanted]:
            self._drop(key)
        for key, path in wanted.items():
            if key in self._events or self._poll:
                continue
            try:
                if can_notify(path):
                    self._events[key] = (path, FolderEvents(path))
                    self._modes[key] = READ  # it was not watched until now
            except OSError:
                pass  # not there, or its file system has no notifications
        self.unwatched = {key for key in wanted if key not in self._events}

    def _drop(self, key):
        self._events.pop(key)[1].close()
        self.unwatched.add(key)

    def collect(self, known):
        """Take the events that have come in. known: keys of the scanned folders; events elsewhere do not matter."""
        for key, (place, events) in list(self._events.items()):
            try:
                found, lost = events.read()
            except OSError:  # e.g. the folder was deleted
                self._drop(key)
                continue
            self._lost = self._lost or lost
            for action, name in found:
                path = os.path.join(place, name)
                folder = _key(os.path.dirname(path))
                if folder in known:
                    self._reread.add(folder)
                    if action == APPEARED:  # perhaps a folder, whose contents are not reported
                        self._modes[_key(path)] = READ
                elif "~" in name:  # perhaps a short name such as PROGRA~1, which the snapshot does not have
                    self._modes[_key(self._root)] = CHECK

    def take(self):
        """Returns (folders to read, modes, whether events were lost) for _run, and starts afresh."""
        for key, (_, events) in list(self._events.items()):
            if not events.still_there():
                self._drop(key)
        modes = {**dict.fromkeys(self.unwatched, CHECK), **self._modes}
        result = self._reread, modes, self._lost
        self._reread, self._modes, self._lost = set(), {}, False
        return result

    def close(self):
        for key in list(self._events):
            self._drop(key)


class _Stopped(BaseException):
    """Ends a check early; BaseException so that nothing on the way mistakes it for a problem."""


class Watcher:
    """
    A running watch (see watch()). Attributes: snapshot (the newest state), last_error, running, and notified:
    True while Windows reports the changes, False while the folders are checked by looking at them.
    """

    def __init__(self, snapshot, callback, interval, full_interval, on_error, detect_moves, check_first, signals=None):
        self.snapshot = snapshot
        self.last_error = None
        self._callback = callback
        self._interval = interval
        self._full_interval = full_interval
        self._on_error = on_error
        self._detect_moves = detect_moves
        self._check_first = check_first
        self._stop = threading.Event()
        self._busy = {}      # folder key -> read it at every check until this time
        self._known = set()  # problems already reported
        self._signals = signals if signals is not None else _Signals(snapshot.root, poll=True)
        self._thread = threading.Thread(target=self._loop, name="filer-watch", daemon=True)
        self._thread.start()

    @property
    def running(self):
        return self._thread.is_alive()

    @property
    def notified(self):
        return self.running and not self._signals.unwatched

    def stop(self):
        """Stop watching. When it returns, the callback is not running and will not be called again."""
        self._stop.set()
        if threading.current_thread() is not self._thread:  # stop() may be called inside the callback
            self._thread.join()

    def join(self, timeout=None):
        """Wait until watching ends (Ctrl+C works meanwhile). Returns True if it has ended."""
        end = None if timeout is None else time.monotonic() + timeout
        while self.running and (end is None or time.monotonic() < end):
            self._thread.join(0.2 if end is None else max(0, min(0.2, end - time.monotonic())))
        return not self.running

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.stop()

    def _report(self, *_):
        if self._stop.is_set():
            raise _Stopped

    def _problem(self, error):
        self.last_error = error
        if self._on_error is not None:
            self._on_error(error)

    def _pause(self, seconds):
        """Wait, taking in events meanwhile. Returns True when watching was stopped."""
        end = time.monotonic() + seconds
        while True:
            left = max(0, end - time.monotonic())
            if self._stop.wait(min(left, _COLLECT_SECONDS) if self._signals.active else left):
                return True
            self._signals.collect(self.snapshot._folders)
            if time.monotonic() >= end:
                return False

    def _loop(self):
        try:
            self._watch()
        finally:
            self._signals.close()

    def _watch(self):
        never = float("inf")
        started = time.monotonic()
        next_full = started if self._check_first else started + (self._full_interval or never)
        allowed = started  # after a full check, the earliest time for an extra one
        wait, failing = (0 if self._check_first else self._interval), False
        while not self._pause(wait):
            wait = self._interval
            begin = time.monotonic()
            self._busy = {key: until for key, until in self._busy.items() if until > begin}
            signals = self._signals
            signals.follow([self.snapshot.root, *self.snapshot._followed])
            reread, modes, lost = signals.take()
            if lost:  # too much happened at once: look everywhere now, and for edited files as soon as reasonable
                modes[_key(self.snapshot.root)] = CHECK
                next_full = min(next_full, max(begin, allowed))
            if not (reread or modes or self._busy or begin >= next_full):
                continue  # nothing happened
            try:
                result = _run(self.snapshot.root, self.snapshot.options, self.snapshot, begin < next_full,
                              self._detect_moves, self._report, reread=reread.union(self._busy), modes=modes)
            except _Stopped:
                return
            except Exception as e:  # e.g. the drive is unplugged: keep the last state and try again
                if not failing:
                    failing = True
                    self._problem(e)
                next_full = begin  # look at everything once it is back
                continue
            failing = False
            now = time.monotonic()
            if not result.quick:
                # On a huge tree a full check takes long: never spend more than about a tenth of the time on them
                allowed = now + 10 * (now - begin)
                next_full = max(now + self._full_interval, allowed) if self._full_interval else never
            self.snapshot = result.snapshot
            for change in result.changes:
                if change.tag in (TAG_NEW, TAG_MODIFIED, TAG_MOVED):
                    self._busy[_key(change.new.folder)] = now + _BUSY_SECONDS
            problems = set(result.errors)
            for error in result.errors:
                if error not in self._known:
                    self._problem(error)
            self._known = problems
            if result.changes and not self._stop.is_set():
                try:
                    self._callback(result)
                except Exception as e:
                    if self._on_error is None:
                        raise  # shown by Python, and watching ends: never lose changes silently
                    self._problem(e)


def watch(path, callback, *, interval=2.0, full_interval=60.0, snapshot=None, on_error=None, detect_moves=True,
          poll=False, **options):
    """
    Watch a folder and its sub-folders in a background thread. Returns a Watcher (stop(), or use `with`).

    Parameters:
        callback: function(TreeComparison), called from the background thread when something changed.
        interval: changes are collected and reported this often, in seconds. Without notifications from the
            system it is the time between quick checks.
        full_interval: seconds between full checks. With notifications they are only a safety net; without
            them they are what finds files edited in place. None makes no regular full checks. On very large
            trees full checks are made less often, to limit the load.
        snapshot: continue from an earlier TreeSnapshot (see load_snapshot): what changed since then is
            reported first. Its own scan options are used, so `options` must be empty.
            Without it, the present state is read before this function returns, and only later changes count.
        on_error: function(problem) for a folder that cannot be read (ScanError), a failed check such as an
            unplugged drive (an exception; watching goes on), and errors raised by your callback. A lasting
            problem is reported once. Without on_error, an error in your callback ends the watching.
        detect_moves: see compare_tree.
        poll: True always looks at the disk and never uses Windows' notifications. While those are used,
            Windows does not let anyone rename the folders above the watched one, or eject its drive.
        options: extensions, kinds, skip_folders, exclude, max_depth, filters... (see iter_folders).

    A file that is still being written is reported as New and then as Modified while it grows.
    """
    if not callable(callback):
        raise TypeError("callback must be a function taking the TreeComparison")
    if on_error is not None and not callable(on_error):
        raise TypeError("on_error must be a function")
    if not interval > 0 or (full_interval is not None and not full_interval > 0):
        raise ValueError("interval and full_interval must be larger than 0")
    if snapshot is None:
        path = os.fspath(path)
        signals = _Signals(path, poll)  # first, so that no change is missed during the scan
        try:
            start = snapshot_tree(path, **options)
        except BaseException:
            signals.close()
            raise
    else:
        if not isinstance(snapshot, TreeSnapshot):
            raise TypeError("snapshot must be a TreeSnapshot")
        if options:
            raise ValueError(f"a snapshot already has its scan options; remove {sorted(options)}")
        if _key(os.path.abspath(path)) != _key(os.path.abspath(snapshot.root)):
            raise ValueError(f"the snapshot is of {snapshot.root!r}, not {path!r}")
        start = snapshot
        signals = _Signals(start.root, poll)
    return Watcher(start, callback, interval, full_interval, on_error, detect_moves, snapshot is not None, signals)
