"""
Be told when files in a folder tree change.

    from Filing import watch

    def changed(result):                          # a TreeComparison, see Filing.tree
        for change in result.changes:
            print(change.tag, change.path)        # New, Modified, Deleted, Moved

    with watch(r"D:\\Work", changed, extensions=[".pdf", ".dwg"]) as watcher:
        watcher.join()                            # or do something else; stop() ends it

It looks at the disk repeatedly (no extra packages, and it works on network drives). Quick checks find new,
deleted and moved files within `interval` seconds. Files edited in place do not change their folder's date,
so they are found by the full check made every `full_interval` seconds (sooner in folders where something
just changed). Watching only reads; it never changes a file.
"""
from __future__ import annotations

import os
import threading
import time

from Filing.compare import TAG_MODIFIED, TAG_MOVED, TAG_NEW
from Filing.tree import TreeSnapshot, _key, _run, snapshot_tree

__all__ = ["Watcher", "watch"]

_BUSY_SECONDS = 10  # a folder with a change is read at every check for this long: a file may still be growing


class _Stopped(BaseException):
    """Ends a check early; BaseException so that nothing on the way mistakes it for a problem."""


class Watcher:
    """A running watch (see watch()). Attributes: snapshot (the newest state), last_error, running."""

    def __init__(self, snapshot, callback, interval, full_interval, on_error, detect_moves, check_first):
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
        self._thread = threading.Thread(target=self._loop, name="filer-watch", daemon=True)
        self._thread.start()

    @property
    def running(self):
        return self._thread.is_alive()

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

    def _loop(self):
        never = float("inf")
        started = time.monotonic()
        next_full = started if self._check_first else started + (self._full_interval or never)
        wait, failing = (0 if self._check_first else self._interval), False
        while not self._stop.wait(wait):
            wait = self._interval
            begin = time.monotonic()
            self._busy = {key: until for key, until in self._busy.items() if until > begin}
            try:
                result = _run(self.snapshot.root, self.snapshot.options, self.snapshot, begin < next_full,
                              self._detect_moves, self._report, reread=self._busy)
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
                next_full = now + max(self._full_interval, 10 * (now - begin)) if self._full_interval else never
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
          **options):
    """
    Watch a folder and its sub-folders in a background thread. Returns a Watcher (stop(), or use `with`).

    Parameters:
        callback: function(TreeComparison), called from the background thread when something changed.
        interval: seconds between quick checks.
        full_interval: seconds between full checks, which also find files edited in place. None makes only
            quick checks. On very large trees full checks are made less often, to limit the load.
        snapshot: continue from an earlier TreeSnapshot (see load_snapshot): what changed since then is
            reported first. Its own scan options are used, so `options` must be empty.
            Without it, the present state is read before this function returns, and only later changes count.
        on_error: function(problem) for a folder that cannot be read (ScanError), a failed check such as an
            unplugged drive (an exception; watching goes on), and errors raised by your callback. A lasting
            problem is reported once. Without on_error, an error in your callback ends the watching.
        detect_moves: see compare_tree.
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
        start = snapshot_tree(path, **options)
    else:
        if not isinstance(snapshot, TreeSnapshot):
            raise TypeError("snapshot must be a TreeSnapshot")
        if options:
            raise ValueError(f"a snapshot already has its scan options; remove {sorted(options)}")
        if _key(os.path.abspath(path)) != _key(os.path.abspath(snapshot.root)):
            raise ValueError(f"the snapshot is of {snapshot.root!r}, not {path!r}")
        start = snapshot
    return Watcher(start, callback, interval, full_interval, on_error, detect_moves, snapshot is not None)
