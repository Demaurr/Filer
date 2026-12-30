"""
The scan core: read a folder tree as compact file records, folder by folder.

    from Filing import iter_files, iter_folders, list_folder, files_by_kind

    for record in iter_files(r"D:\\Work", extensions=[".pdf", ".docx", ".dwg"]):   # leave out for all files
        print(record.path, record.size, record.mtime_ns)        # arrives while the scan is running

    listing = list_folder(r"D:\\Work\\Reports")                   # this folder only, no sub-folders
    if listing.complete:
        ...                                                     # safe to treat missing files as deleted

    groups = files_by_kind(r"D:\\Work")                          # every file, sorted by kind in one walk

Every real folder is read once: a Windows junction that leads back into the scanned folder is not followed.
Nothing here prints. What could not be read is returned as ScanError objects, so a folder that was
unreadable for a moment is never mistaken for an empty one. All files are included unless you ask for
some (FileStatsCollector, in contrast, looks at media files by default).
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from Filing.errors import ScanLimitError
from Filing.filters import FileFilter, parse_time
from Filing.ignore import load_ignore_rules
from Filing.organizer import CATEGORIES, categorize
from Filing.progress import make_reporter, STAGE_SCAN

__all__ = ["FileRecord", "FolderListing", "ScanError", "iter_folders", "iter_files", "list_folder", "files_by_kind"]

# The kinds know more picture types than the {type} folders of Organizer, which stay as they were in 1.7 so that
# files are not suddenly put in another folder
_EXTENSIONS_BY_KIND = {**CATEGORIES, "Images": CATEGORIES["Images"] | {".jfif", ".avif", ".apng"}}
KINDS = tuple(_EXTENSIONS_BY_KIND) + ("Other",)


def format_size(size):
    """2048 -> '2.00 KB'."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
        if size < 1024.0:
            break
        size /= 1024.0
    return "{:.2f} {}".format(size, unit)


def format_timestamp(timestamp):
    """Format a timestamp as 'YYYY-MM-DD HH:MM:SS' (local time)."""
    return datetime.fromtimestamp(timestamp).isoformat(sep=' ', timespec='seconds')


def _seconds(ns):
    """Nanoseconds as the same float os.stat() reports, so formatted dates are identical to the older scans'."""
    whole, rest = divmod(ns, 1_000_000_000)
    return whole + 1e-9 * rest


class FileRecord(Mapping):
    """
    One file: exact numbers, with formatted text made only when asked for.

    Attributes: folder, name, size (bytes), mtime_ns and created_ns (nanoseconds since 1970).
    Derived:    path, extension ('.jpg', lower case), kind ('Images', 'Videos', ...), modified and created
                (local datetime).

    A record can also be read like the dicts in FileStatsCollector.file_stats (record["File Name"]), with the
    extra key 'mtime_ns', so it works with compare_snapshots, FileFilter.matches and Organizer.
    to_dict() gives a plain dict with exactly the classic keys.
    """
    __slots__ = ("folder", "name", "size", "mtime_ns", "created_ns")

    def __init__(self, folder, name, size, mtime_ns, created_ns):
        self.folder = folder
        self.name = name
        self.size = size
        self.mtime_ns = mtime_ns
        self.created_ns = created_ns

    @property
    def path(self):
        return os.path.join(self.folder, self.name)

    @property
    def extension(self):
        return os.path.splitext(self.name.lower())[1]

    @property
    def kind(self):
        extension = self.extension
        return "Images" if extension in _EXTENSIONS_BY_KIND["Images"] else categorize(extension)

    @property
    def modified(self):
        return datetime.fromtimestamp(_seconds(self.mtime_ns))

    @property
    def created(self):
        return datetime.fromtimestamp(_seconds(self.created_ns))

    def to_dict(self, format_size=format_size, format_timestamp=format_timestamp):
        """A plain dict with the classic keys and formatted text (see FileStatsCollector.file_stats)."""
        modified = format_timestamp(_seconds(self.mtime_ns))
        return {
            'File Name': self.name,
            'File Type': self.extension,
            'File Size (Bytes)': self.size,
            'File Size (Human Readable)': format_size(self.size),
            'Creation Date': modified if self.created_ns == self.mtime_ns else format_timestamp(_seconds(self.created_ns)),
            'Modification Date': modified,
            'Source Folder': self.folder,
        }

    @classmethod
    def from_dict(cls, record):
        """
        A FileRecord from a classic record or a CSV row. Times come from 'mtime_ns' if present, otherwise
        from the date text, which is only exact to the second.
        """
        mtime_ns = record.get("mtime_ns")
        if mtime_ns is None:
            mtime_ns = int(parse_time(record["Modification Date"])) * 1_000_000_000
        created = record.get("Creation Date")
        created_ns = mtime_ns if created is None else int(parse_time(created)) * 1_000_000_000
        return cls(record["Source Folder"], record["File Name"], int(record["File Size (Bytes)"]), int(mtime_ns), created_ns)

    # ---- dict-style reading ---------------------------------------------------------------

    def __getitem__(self, key):
        try:
            return _FIELDS[key](self)
        except KeyError:
            raise KeyError(key) from None

    def __iter__(self):
        return iter(_FIELDS)

    def __len__(self):
        return len(_FIELDS)

    def _values(self):
        return self.folder, self.name, self.size, self.mtime_ns, self.created_ns

    def __eq__(self, other):
        if isinstance(other, FileRecord):
            return self._values() == other._values()
        return NotImplemented

    def __hash__(self):
        return hash(self._values())

    def __repr__(self):
        return f"FileRecord({self.path!r}, size={self.size}, mtime_ns={self.mtime_ns})"


_FIELDS = {
    'File Name': lambda r: r.name,
    'File Type': lambda r: r.extension,
    'File Size (Bytes)': lambda r: r.size,
    'File Size (Human Readable)': lambda r: format_size(r.size),
    'Creation Date': lambda r: format_timestamp(_seconds(r.created_ns)),
    'Modification Date': lambda r: format_timestamp(_seconds(r.mtime_ns)),
    'Source Folder': lambda r: r.folder,
    'mtime_ns': lambda r: r.mtime_ns,
}


@dataclass(frozen=True)
class ScanError:
    """
    Something that could not be read.

    folder: the folder being read.   path: what failed (the folder itself, or one entry in it).
    kind: 'permission', 'missing' or 'other'.   message: the system's text.
    """
    folder: str
    path: str
    kind: str
    message: str

    @classmethod
    def _of(cls, folder, path, error):
        kind = ("permission" if isinstance(error, PermissionError)
                else "missing" if isinstance(error, FileNotFoundError) else "other")
        return cls(folder, path, kind, str(error))


@dataclass
class FolderListing:
    """
    One folder: its files (that passed the filters), the sub-folders a scan goes into, and any errors.
    Only when `complete` is True does a file's absence mean that it is not there (or was filtered out).
    """
    path: str
    files: list = field(default_factory=list)
    folders: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    @property
    def complete(self):
        return not self.errors


def split_skip_folders(skip_folders):
    """Split skip entries into (set of folder names, set of absolute folder paths), normalised for comparison."""
    names, paths = set(), set()
    for skip in skip_folders or ():
        skip = str(skip).strip()
        if not skip:
            continue
        if os.sep in skip or (os.altsep and os.altsep in skip) or os.path.splitdrive(skip)[0]:
            paths.add(os.path.normcase(os.path.abspath(skip)))
        else:
            names.add(os.path.normcase(skip))
    return names, paths


def _created_ns(info):
    """Creation time: st_birthtime where the system has it, else st_ctime."""
    exact = getattr(info, "st_birthtime_ns", None)
    if exact is not None:
        return exact
    birth = getattr(info, "st_birthtime", None)
    return info.st_ctime_ns if birth is None else round(birth * 1e9)


_JUNCTION_TAG = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT


def _is_junction(entry):
    """A Windows junction. is_dir(follow_symlinks=False) says True for it, although it leads somewhere else."""
    if os.name != "nt":
        return False
    check = getattr(entry, "is_junction", None)  # Python 3.12+
    if check is not None:
        return check()
    return getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0) == _JUNCTION_TAG


def _real_key(path):
    return os.path.normcase(os.path.normpath(path))


class RealFolders:
    """
    Makes one scan visit every real folder once, although Windows junctions can give a folder several paths.

    A junction is followed only if it leads to a place this scan does not reach otherwise. One that leads back
    into the scanned tree is left out: its files are found under their own path. (Symbolic links to folders are
    never followed.) Without junctions this costs no disk access.
    """

    def __init__(self, root):
        self._root = root
        self._covered = None  # keys of the real folders whose whole tree belongs to the scan: root, junction targets

    def _start(self):
        if self._covered is None:
            self._real_root = os.path.realpath(self._root)
            self._covered = {_real_key(self._real_root)}

    def _is_covered(self, key):
        return any(key == top or key.startswith(top.rstrip(os.sep) + os.sep) for top in self._covered)

    def select(self, children, real=None):
        """
        children: [(path, rel, whether it is a junction)] of one folder.
        real: the folder's real path if it was reached through a junction, else None.
        Returns [(path, rel, real)] of the children to visit.
        """
        chosen = []
        for path, rel, junction in children:
            if junction:
                self._start()
                target = os.path.realpath(path)
                key = _real_key(target)
                parent = real if real is not None else os.path.join(self._real_root, os.path.dirname(rel))
                # A junction that cannot be resolved keeps its own path: visit it, so that the problem is reported
                if key != _real_key(os.path.join(parent, os.path.basename(path))) and self._is_covered(key):
                    continue
                self._covered.add(key)
                chosen.append((path, rel, target))
            elif real is None:
                chosen.append((path, rel, None))
            else:
                target = os.path.join(real, os.path.basename(path))
                if _real_key(target) not in self._covered:  # e.g. a junction led to the parent of the scanned folder
                    chosen.append((path, rel, target))
        return chosen

    def enter(self, rel):
        """Go straight to the folder `rel` below root. Returns its real path if a junction is on the way, else None."""
        if os.name != "nt" or not rel:
            return None
        self._start()
        path, real, linked = self._root, self._real_root, False
        if _real_key(os.path.realpath(os.path.join(path, rel))) == _real_key(os.path.join(real, rel)):
            return None
        for name in rel.split("/"):
            path = os.path.join(path, name)
            target = os.path.realpath(path)
            if _real_key(target) != _real_key(os.path.join(real, name)):
                self._covered.add(_real_key(target))
                linked = True
            real = target
        return real if linked else None


class Scanner:
    """The engine behind every scan. extensions=None means all files."""

    def __init__(self, extensions=None, skip_folders=None, rules=None, file_filter=None, created_ns=_created_ns,
                 max_files=None, max_depth=None):
        self.extensions = extensions
        self.rules = rules
        self.file_filter = file_filter if file_filter is not None and file_filter.active else None
        self.skip_names, self.skip_paths = split_skip_folders(skip_folders)
        self.created_ns = created_ns
        self.max_files = _limit("max_files", max_files, 1)
        self.max_depth = _limit("max_depth", max_depth, 0)

    def check_count(self, count):
        if self.max_files is not None and count > self.max_files:
            raise ScanLimitError(f"more than {self.max_files} files found (max_files)")

    def _skipped_path(self, path):
        return bool(self.skip_paths) and os.path.normcase(os.path.abspath(path)) in self.skip_paths

    def read_folder(self, folder, rel=""):
        """
        List one folder. rel: its path below the scanned root with / separators (used by ignore rules).
        Returns (FolderListing, [(sub-folder, its rel, whether it is a junction)]). All sub-folders are in it;
        RealFolders decides which of them a scan visits.
        """
        extensions, rules, file_filter = self.extensions, self.rules, self.file_filter
        skip_names, skip_paths, created_ns = self.skip_names, self.skip_paths, self.created_ns
        listing = FolderListing(folder)
        files, children = listing.files, []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        name = entry.name
                        if entry.is_dir(follow_symlinks=False):
                            child = rel + "/" + name if rel else name
                            if rules is not None and rules.dir_ignored(child):
                                continue
                            if skip_names and os.path.normcase(name) in skip_names:
                                continue
                            if skip_paths and self._skipped_path(entry.path):
                                continue
                            children.append((entry.path, child, _is_junction(entry)))
                        elif entry.is_file():
                            if extensions is not None and not name.lower().endswith(extensions):
                                continue
                            if file_filter is not None and not file_filter.name_ok(name):
                                continue  # rejected by name: no stat call needed
                            if rules is not None and rules.file_ignored(rel + "/" + name if rel else name):
                                continue
                            info = entry.stat()
                            if file_filter is not None and not file_filter.stat_ok(info.st_size, info.st_mtime):
                                continue
                            files.append(FileRecord(folder, name, info.st_size, info.st_mtime_ns, created_ns(info)))
                    except OSError as e:  # one bad entry does not hide the others
                        listing.errors.append(ScanError._of(folder, entry.path, e))
        except Exception as e:
            listing.errors.append(ScanError._of(folder, folder, e))
        listing.folders = [path for path, _, _ in children]
        return listing, children

    def walk(self, root):
        """Yield a FolderListing for root and every folder below it. A folder is read when it is its turn."""
        if self._skipped_path(root):
            return
        places = RealFolders(root)
        stack = [(root, "", None, 0)]
        found = 0
        while stack:
            path, rel, real, depth = stack.pop()
            listing, children = self.read_folder(path, rel)
            if depth == self.max_depth:
                listing.folders = []  # the scan does not go into them
            else:
                chosen = places.select(children, real)
                listing.folders = [child for child, _, _ in chosen]
                stack.extend((*child, depth + 1) for child in chosen)
            found += len(listing.files)
            self.check_count(found)
            yield listing


def _limit(name, value, smallest):
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < smallest):
        raise ValueError(f"{name} must be a whole number of at least {smallest}, or None for no limit")
    return value


def _make_scanner(root, extensions, kinds, skip_folders, exclude, ignore_file, filters,
                  max_files=None, max_depth=None):
    if not os.path.isdir(root):
        raise FileNotFoundError(f"Folder '{root}' doesn't exist.")
    if kinds is not None:
        wanted = _kind_extensions(kinds)
        extensions = wanted if extensions is None else tuple(_clean_extensions(extensions)) + wanted
    elif extensions is not None:
        extensions = _clean_extensions(extensions)
    return Scanner(extensions, skip_folders, load_ignore_rules(root, exclude, ignore_file), FileFilter(**filters),
                   max_files=max_files, max_depth=max_depth)


def _clean_extensions(extensions):
    """'jpg', '.JPG' -> '.jpg'."""
    if isinstance(extensions, str):
        extensions = (extensions,)
    return tuple("." + e.strip().lower().lstrip(".") for e in extensions if e.strip(" ."))


def _kind_extensions(kinds):
    result = []
    for kind in (kinds,) if isinstance(kinds, str) else kinds:
        if kind not in _EXTENSIONS_BY_KIND:
            raise ValueError(f"Unknown kind {kind!r}; use {sorted(_EXTENSIONS_BY_KIND)}, or extensions=[...]")
        result.extend(sorted(_EXTENSIONS_BY_KIND[kind]))
    return tuple(result)


def iter_folders(root, *, extensions=None, kinds=None, skip_folders=None, exclude=None, ignore_file=True,
                 max_files=None, max_depth=None, progress=None, **filters):
    """
    Scan root and its sub-folders, yielding one FolderListing per folder as soon as it has been read.

    Parameters:
        extensions: only files with these extensions, e.g. ['.jpg', 'png'] (default: all files).
        kinds: only these kinds: 'Images', 'Videos', 'Audio', 'Documents', 'Archives', 'Code'.
            With extensions as well, files that match either are included.
        skip_folders, exclude, ignore_file: folders and files to leave out (see FileStatsCollector).
        filters: min_size, max_size, modified_after, modified_before, name_glob, name_regex.
        max_depth: how many levels of sub-folders to go into: 0 is root only, 1 adds its direct sub-folders.
            Default None: all of them.
        max_files: a safety stop. If more files than this match, ScanLimitError is raised, so a result is
            never silently incomplete. Default None: no limit.
        progress: function(stage, done, total) (see Filing.progress).

    Raises FileNotFoundError immediately if root is not a folder. Later problems are in FolderListing.errors.
    To stop early, simply stop iterating.
    """
    root = os.fspath(root)
    scanner = _make_scanner(root, extensions, kinds, skip_folders, exclude, ignore_file, filters,
                            max_files, max_depth)
    report = make_reporter(progress)

    def run():
        count = 0
        for listing in scanner.walk(root):
            count += 1
            report(STAGE_SCAN, count, None)
            yield listing
        report(STAGE_SCAN, count, count)

    return run()


def iter_files(root, *, on_error=None, **options):
    """
    Scan root and its sub-folders, yielding FileRecords folder by folder while the scan runs. Only one
    folder's records are held at a time.

    on_error: function(ScanError) called for everything that could not be read. Without it such problems
    are skipped; use it (or iter_folders) if you treat missing files as deleted.
    Other options: see iter_folders.
    """
    listings = iter_folders(root, **options)  # checks root and the options now, not at the first file

    def run():
        for listing in listings:
            if on_error is not None:
                for error in listing.errors:
                    on_error(error)
            yield from listing.files

    return run()


def list_folder(path, *, root=None, extensions=None, kinds=None, skip_folders=None, exclude=None,
                ignore_file=True, **filters):
    """
    Read one folder, without its sub-folders, and return a FolderListing.

    root: the folder of the whole scan. Ignore rules (exclude, .filerignore) belong to it, so pass it when
    re-reading one folder of a bigger scan, to get the same files that scan would. Default: path itself.
    A folder that has gone or cannot be read does not raise: see FolderListing.errors.
    Other options: see iter_folders.
    """
    path = os.fspath(path)
    base = path if root is None else root
    rel = ""
    if root is not None:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        if rel == "..":
            raise ValueError(f"{path!r} is not inside {root!r}")
        if rel.startswith("../"):
            raise ValueError(f"{path!r} is not inside {root!r}")
        rel = "" if rel == "." else rel
    elif not os.path.isdir(path):
        try:
            os.scandir(path).close()
        except OSError as e:
            return FolderListing(path, errors=[ScanError._of(path, path, e)])
    scanner = _make_scanner(base, extensions, kinds, skip_folders, exclude, ignore_file, filters)
    listing, children = scanner.read_folder(path, rel)
    places = RealFolders(base)
    listing.folders = [child for child, _, _ in places.select(children, places.enter(rel))]
    return listing


def files_by_kind(root, kinds=None, *, on_error=None, **options):
    """
    Sort files of any type into groups in a single pass over the disk.

    kinds: how to group:
        None (default)                      every file, by kind: Images, Videos, Audio, Documents, Archives,
                                            Code, and Other for everything else;
        ['.pdf', '.dwg', 'Images']          any mix of extensions (starting with a dot) and kinds;
        {'Drawings': ['.dwg', '.dxf']}      your own groups of extensions.
    A file goes into the first group that fits, except that 'Other' only takes files no other group wants.
    Files that fit no group are left out. Returns {group: [FileRecord, ...]}, with every group present.
    Other options: see iter_files (not extensions or kinds).
    """
    takes_other = False
    if isinstance(kinds, Mapping):
        groups = {name: _clean_extensions(extensions) for name, extensions in kinds.items()}
    else:
        groups = {}
        for name in KINDS if kinds is None else (kinds,) if isinstance(kinds, str) else kinds:
            if name == "Other":
                takes_other, groups[name] = True, ()
            else:
                groups[name] = _clean_extensions(name) if name.startswith(".") else _kind_extensions(name)
    result = {name: [] for name in groups}
    wanted = None if takes_other else [e for extensions in groups.values() for e in extensions]
    for record in iter_files(root, extensions=wanted, on_error=on_error, **options):
        lowered = record.name.lower()
        for name, extensions in groups.items():
            if lowered.endswith(extensions):
                result[name].append(record)
                break
        else:
            if takes_other and record.kind == "Other":
                result["Other"].append(record)
    return result
