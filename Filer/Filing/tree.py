"""
Find out what changed in a folder tree since an earlier scan.

    from Filing import snapshot_tree, compare_tree

    before = snapshot_tree(r"D:\\Work")               # every file; or extensions=[".pdf", ".dwg"]
    ...
    result = compare_tree(before)               # full check: reads every folder
    for change in result.changes:               # New, Modified, Deleted, Moved
        print(change.tag, change.path)
    before = result.snapshot                    # start from here next time

    result = compare_tree(before, quick=True)   # reads only folders whose date changed

A folder's date changes when something in it is added, removed or renamed, but NOT when a file is edited
in place. So quick=True is much faster and misses edited files in folders where nothing else happened.
The next full check still finds them. result.quick says which kind of check was made.

What cannot be read is never reported as deleted: the earlier records are kept, and the problem is in
result.errors. Nothing here prints or changes a file.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date

from Filing.compare import Change, TAG_DELETED, TAG_MODIFIED, TAG_MOVED, TAG_NEW
from Filing.errors import SnapshotError
from Filing.filters import parse_time
from Filing.progress import make_reporter, STAGE_SCAN
from Filing.scan import FileRecord, RealFolders, _make_scanner

__all__ = ["TreeSnapshot", "TreeComparison", "snapshot_tree", "compare_tree", "save_snapshot", "load_snapshot"]

# A folder changed this shortly before it was read may change again without getting a new date (some file
# systems store dates in steps of 2 seconds), so its date is not trusted by the next quick check.
_SETTLE_NS = 2_000_000_000

# What a check does with a folder it knows. Sub-folders are treated at least as thoroughly as their parent.
KEEP, CHECK, READ = 0, 1, 2  # believe the snapshot; read it if its date changed; read it


def _key(path):
    return os.path.normcase(os.path.normpath(path))


@dataclass
class _Folder:
    path: str
    mtime_ns: int   # date before the folder was read; None if it must be read again next time
    files: list
    folders: list   # all sub-folders, also junctions that were not followed
    junctions: tuple = ()  # those of `folders` that are Windows junctions


class TreeSnapshot:
    """The state of a folder tree at one moment. Made by snapshot_tree() and compare_tree(); treat it as read-only."""

    def __init__(self, root, options):
        self.root = root
        self.options = options  # the scan options, used again by compare_tree
        self.errors = []
        self._rules = ()
        self._folders = {}
        self._followed = []  # junctions that were followed

    @property
    def complete(self):
        """False if something could not be read."""
        return not self.errors

    @property
    def files(self):
        """Every FileRecord, folder by folder."""
        return [record for folder in self._folders.values() for record in folder.files]

    def __len__(self):
        return sum(len(folder.files) for folder in self._folders.values())

    def __repr__(self):
        return f"TreeSnapshot({self.root!r}, {len(self)} files in {len(self._folders)} folders)"


@dataclass
class TreeComparison:
    """
    changes: list of Change (New, Modified, Deleted, Moved). Unchanged files are not listed.
    snapshot: the new state, for the next compare_tree().
    quick: True if only folders with a new date were read, so files edited in place may be missing.
    folders_read, folders_skipped: how much work was done.
    """
    changes: list
    snapshot: TreeSnapshot
    quick: bool
    folders_read: int = 0
    folders_skipped: int = 0
    counts: Counter = field(init=False)

    def __post_init__(self):
        self.counts = Counter(change.tag for change in self.changes)

    @property
    def errors(self):
        return self.snapshot.errors

    @property
    def complete(self):
        return self.snapshot.complete


def snapshot_tree(root, *, progress=None, **options):
    """
    Scan root and its sub-folders and keep the result for compare_tree().

    options: extensions, kinds, skip_folders, exclude, ignore_file, max_files, max_depth and the filters (see iter_folders).
    Raises FileNotFoundError if root is not a folder.
    """
    return _run(root, options, None, False, True, progress).snapshot


def compare_tree(snapshot, *, quick=False, detect_moves=True, progress=None):
    """
    Look at the disk again, with the options of the snapshot, and return a TreeComparison.

    quick: read only folders whose date changed. Much faster, but files edited in place are missed (see the
        module text). If the ignore rules changed since the snapshot, a full check is made instead.
    detect_moves: report a file that was moved or renamed as one Moved change, not as Deleted and New.

    The snapshot itself is not changed. Raises FileNotFoundError if the root folder is gone, so that an
    unplugged drive does not look like thousands of deleted files.
    """
    if not isinstance(snapshot, TreeSnapshot):
        raise TypeError("compare_tree needs a TreeSnapshot (see snapshot_tree); for lists use compare_snapshots")
    return _run(snapshot.root, snapshot.options, snapshot, quick, detect_moves, progress)


def _folder_date(path, now):
    """The folder's date, or None if it is unknown or too fresh to be trusted later."""
    try:
        mtime_ns = os.stat(path).st_mtime_ns  # not from the parent's listing: Windows updates that late
    except OSError:
        return None
    return mtime_ns if mtime_ns < now - _SETTLE_NS else None


def _run(root, options, old, quick, detect_moves, progress, reread=(), modes=None):
    # For quick checks by watch(). reread: keys of folders to read in any case.
    # modes: {folder key: KEEP, CHECK or READ, for it and everything below}; root is KEEP if not in it.
    root = os.fspath(root)
    options = dict(options)
    given = {name: options.pop(name, default) for name, default in
             (("extensions", None), ("kinds", None), ("skip_folders", None), ("exclude", None), ("ignore_file", True),
              ("max_files", None), ("max_depth", None))}
    scanner = _make_scanner(root, given["extensions"], given["kinds"], given["skip_folders"], given["exclude"],
                            given["ignore_file"], options, given["max_files"], given["max_depth"])
    new = TreeSnapshot(root, old.options if old is not None else {**given, **options})
    new._rules = tuple(scanner.rules.patterns) if scanner.rules is not None else ()
    quick = quick and old is not None and new._rules == old._rules
    known = old._folders if old is not None else {}
    report = make_reporter(progress)
    changes, created, read, skipped, found = [], [], 0, 0, 0

    places = RealFolders(root)
    if modes is None:
        modes = {_key(root): CHECK}
    stack = [] if scanner._skipped_path(root) else [(root, "", None, 0, KEEP if quick else READ)]
    while stack:
        path, rel, real, depth, mode = stack.pop()
        key = _key(path)
        mode = max(mode, modes.get(key, KEEP))
        before = known.get(key)
        # A folder without a date was changing or unreadable: read it again
        same = mode != READ and key not in reread and before is not None and before.mtime_ns is not None
        date = None if same and mode == KEEP else _folder_date(path, time.time_ns())
        if same and (mode == KEEP or date == before.mtime_ns):
            skipped += 1
            new._folders[key] = folder = before
            found += len(before.files)
        else:
            read += 1
            listing, children = scanner.read_folder(path, rel)
            junctions = [child for child, _, junction in children if junction]
            if listing.errors:
                new.errors.extend(listing.errors)
                date = None
                if before is not None:
                    kept = _keep_unreadable(listing, before)
                    junctions.extend(p for p in before.junctions if p in kept)
            folders = listing.folders if depth != scanner.max_depth else []
            found += len(listing.files)
            new._folders[key] = folder = _Folder(path, date, listing.files, folders, tuple(junctions) if folders else ())
            if old is not None:
                _compare_files(before.files if before is not None else (), listing.files, changes, created)
        scanner.check_count(found)
        prefix = rel + "/" if rel else ""
        chosen = places.select([(p, prefix + os.path.basename(p), p in folder.junctions) for p in folder.folders], real)
        stack.extend((*child, depth + 1, mode) for child in chosen)
        if folder.junctions:
            new._followed.extend(child for child, _, _ in chosen if child in folder.junctions)
        report(STAGE_SCAN, read + skipped, None)
    report(STAGE_SCAN, read + skipped, read + skipped)

    if old is not None:
        changes = _finish(old, new, changes, created, detect_moves)
    return TreeComparison(changes, new, quick, read, skipped)


def _keep_unreadable(listing, before):
    """Put back what was known about entries that could not be read, so they do not look deleted.
    Returns the sub-folders put back."""
    failed = {_key(error.path) for error in listing.errors}
    everything = _key(listing.path) in failed
    seen = {_key(record.path) for record in listing.files}
    listing.files.extend(r for r in before.files
                         if _key(r.path) not in seen and (everything or _key(r.path) in failed))
    seen = {_key(path) for path in listing.folders}
    kept = [p for p in before.folders if _key(p) not in seen and (everything or _key(p) in failed)]
    listing.folders.extend(kept)
    return kept


def _compare_files(old_files, new_files, changes, created):
    """Compare one folder's files. New files go to `created`; deleted ones are found at the end."""
    old_by_name = {os.path.normcase(r.name): r for r in old_files}
    for record in new_files:
        earlier = old_by_name.get(os.path.normcase(record.name))
        if earlier is None:
            created.append(record)
        elif (earlier.size, earlier.mtime_ns) != (record.size, record.mtime_ns):
            changes.append(Change(record.path, TAG_MODIFIED, earlier, record))


def _finish(old, new, changes, created, detect_moves):
    deleted = []
    for key, folder in old._folders.items():
        now = new._folders.get(key)
        if now is folder:
            continue  # skipped by a quick check
        names = {os.path.normcase(r.name) for r in now.files} if now is not None else ()
        deleted.extend(r for r in folder.files if os.path.normcase(r.name) not in names)

    if detect_moves and created and deleted:
        # A move or rename on one drive keeps all three values; then the same name with size and date
        for signature, unique in ((lambda r: (r.size, r.mtime_ns, r.created_ns), True),
                                  (lambda r: (r.size, r.mtime_ns, os.path.normcase(r.name)), False)):
            pairs = _pair(deleted, created, signature, unique)
            changes.extend(Change(record.path, TAG_MOVED, earlier, record) for earlier, record in pairs)
            gone, come = {id(a) for a, _ in pairs}, {id(b) for _, b in pairs}
            deleted = [r for r in deleted if id(r) not in gone]
            created = [r for r in created if id(r) not in come]
    changes.extend(Change(r.path, TAG_NEW, None, r) for r in created)
    changes.extend(Change(r.path, TAG_DELETED, r, None) for r in deleted)
    return changes


def _pair(deleted, created, signature, unique):
    """Match deleted with created files. unique: only when exactly one file on each side has the signature."""
    sides = defaultdict(lambda: ([], []))
    for side, records in enumerate((deleted, created)):
        for record in records:
            sides[signature(record)][side].append(record)
    return [pair for a, b in sides.values() if a and b and (not unique or len(a) == len(b) == 1) for pair in zip(a, b)]


# ---- files ------------------------------------------------------------------------------

_FORMAT = "filer-snapshot"
_VERSION = 1


def _plain(value):
    """A scan option as JSON data."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, date):  # also datetime
        return parse_time(value)
    if isinstance(value, re.Pattern) and isinstance(value.pattern, str):
        return {"regex": value.pattern, "flags": int(value.flags)}
    if isinstance(value, os.PathLike):
        return _plain(os.fspath(value))
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    raise SnapshotError(f"cannot save the scan option {value!r}")


def _unplain(value):
    if isinstance(value, dict):
        return re.compile(value["regex"], value["flags"])
    return [_unplain(item) for item in value] if isinstance(value, list) else value


def save_snapshot(snapshot, path):
    """
    Write a TreeSnapshot to a JSON file, for load_snapshot() in a later run. An existing file is replaced
    only once the new one is complete. Keep the file outside the scanned folder, or it shows up as a change.
    """
    if not isinstance(snapshot, TreeSnapshot):
        raise TypeError("save_snapshot needs a TreeSnapshot (see snapshot_tree)")
    data = {
        "format": _FORMAT, "version": _VERSION, "root": os.path.abspath(snapshot.root),
        "options": {name: _plain(value) for name, value in snapshot.options.items()},
        "rules": list(snapshot._rules),
        "folders": [[_below(folder.path, snapshot.root), folder.mtime_ns,
                     [[r.name, r.size, r.mtime_ns, r.created_ns] for r in folder.files],
                     [os.path.basename(p) for p in folder.folders],
                     *([[os.path.basename(p) for p in folder.junctions]] if folder.junctions else [])]
                    for folder in snapshot._folders.values()],
    }
    path = os.path.abspath(path)
    handle, temporary = tempfile.mkstemp(prefix=".filer_", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(handle, "w", encoding="ascii") as f:
            f.write(json.dumps(data, separators=(",", ":")))
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def _below(path, root):
    relative = os.path.relpath(path, root)
    return "" if relative == "." else relative.replace(os.sep, "/")


def load_snapshot(path):
    """
    Read a snapshot written by save_snapshot(). The scanned folder itself is not touched; pass the result to
    compare_tree() or watch() to find out what changed since.

    Raises SnapshotError if the file is damaged or not a snapshot, FileNotFoundError if there is none.
    """
    with open(path, encoding="utf-8") as f:
        try:
            data = json.load(f)
        except (ValueError, RecursionError) as e:
            raise SnapshotError(f"{path} is not a Filer snapshot: {e}") from None
    if not isinstance(data, dict) or data.get("format") != _FORMAT:
        raise SnapshotError(f"{path} is not a Filer snapshot")
    if data.get("version") != _VERSION:
        raise SnapshotError(f"{path} was written by another version of Filer (format {data.get('version')!r})")
    try:
        root = data["root"]
        if not isinstance(root, str) or not os.path.isabs(root):
            raise ValueError("invalid root")
        snapshot = TreeSnapshot(root, {str(name): _unplain(value) for name, value in data["options"].items()})
        snapshot._rules = tuple(data["rules"])
        for relative, mtime_ns, files, folders, *more in data["folders"]:
            parts = [_name(part) for part in relative.split("/")] if relative else []
            folder = os.path.join(root, *parts)
            records = [FileRecord(folder, _name(name), _whole(size), _whole(modified), _whole(created))
                       for name, size, modified, created in files]
            snapshot._folders[_key(folder)] = _Folder(folder, None if mtime_ns is None else _whole(mtime_ns), records,
                                                      [os.path.join(folder, _name(name)) for name in folders],
                                                      tuple(os.path.join(folder, _name(n)) for n in (more[0] if more else ())))
    except (KeyError, TypeError, ValueError, AttributeError, re.error) as e:
        raise SnapshotError(f"{path} is damaged: {e}") from None
    return snapshot


def _name(value):
    """A single file or folder name. A file edited by someone else must not lead out of the scanned folder."""
    if not isinstance(value, str) or value in ("", ".", "..") or "\0" in value or "/" in value or os.sep in value \
            or os.path.splitdrive(value)[0]:
        raise ValueError(f"invalid name {value!r}")
    return value


def _whole(value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid number {value!r}")
    return value
