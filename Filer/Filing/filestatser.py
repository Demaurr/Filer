"""
Creates a csv File with the File And Folder Statistics
To Record Which file is from Which Folder

"""

import os
import csv
from array import array
from datetime import datetime
from collections import Counter
from multiprocessing import Pool
import time
import warnings
from Filing.errors import FilerError, ScanLimitError
from Filing.filters import FileFilter
from Filing.compare import compare_snapshots
from Filing.ignore import load_ignore_rules
from Filing.progress import make_reporter, STAGE_SCAN, STAGE_READ
from Filing.scan import (FileRecord, RealFolders, Scanner, split_skip_folders, _clean_extensions, _is_junction,
                         _kind_extensions)


def fail(owner, message, error):
    """Report a failed operation: raise it (raise_errors=True), or print it as Filer always did."""
    if getattr(owner, "raise_errors", False):
        if isinstance(error, FilerError):
            raise error
        raise FilerError(message) from error
    print(message)
    warnings.warn("From Filer 2.0.0 this will raise FilerError instead of printing; "
                  "pass raise_errors=True to get that now", DeprecationWarning, stacklevel=3)


class FileStatsCollector:
    """
    A class for gathering statistics on media files within a specified root folder.

    Attributes:
        root_folder (str): The root folder to scan for media files.
        media_extensions (list): List of allowed media file extensions.
        all_files (bool): Flag indicating whether to gather statistics for all files or only media files.
        skip_folders (list): Folder names (or paths) to skip while gathering statistics.
        min_size, max_size: Only keep files within these sizes (bytes or strings like '10MB').
        modified_after, modified_before: Only keep files modified in this time range (inclusive/exclusive).
        name_glob, name_regex: Only keep files whose name matches (a pattern or a list of patterns).
        total_files (int): Total number of files found in the root folder.

    Methods:
        is_media_file(filename): Check if a given filename has a valid media file extension.
        check_root_folder(folder): Check if the specified root folder exists; raise an error if it doesn't.
        format_size(size): Format file size in a human-readable format.
        _gather_file_stats(): Scan the root folder for media files, collect file statistics, and return the obtained statistics.
        _compare_file_stats(existing_files, only_diff): Compare the current file stats with existing file stats(csv).
        generate_file_stats_csv(): Generate a CSV file containing detailed statistics of media files.
        get_file_stats(file_path): Collects and returns statistics for a given file path.
        generate_difference_file_csv(): Generate a difference CSV file comparing current file stats with an existing CSV.
        show_file_size_distribution(): Display the distribution of file sizes.
        print_summary_stats(): Print a summary of file statistics, including total files, total average size, most occurring file type, and total size.
        get_file_typedist(): Get the distribution of file types.
        get_folders_info(): Get information about the distribution of files across folders.
        print_file_types(): Print the distribution of file types.
        get_folder_size_distribution(): Calculate the distribution of folder sizes.
        show_folder_size_distribution(): Print the distribution of folder sizes.
        generate_file_stats_html(): Generates a Html file with all the stats like [Fila Name, Source Folder, File Sizes...].
        generate_summary_html(): Generates a Html file with Summary Statistics like File Type counts, Folder Counts etc.
        sort_by_key(file_stats, key, case_sense=True, reverse=False): Sorts the list of dictionaries by the specified key.
        get_existing_csvdata(csv_path): Returns a Dict of Existing CSV Data.

    Example Usage:
        path = input("Enter a Root Path To Gather Info: ")
        skip_folders = ['.git', '__pycache__', '.idea', 'venv']  # Example folders to skip
        all_files = input("Gather All Files Info: ").lower() == 'yes'
        file_stats_collector = FileStatsCollector(path, all_files=all_files, skip_folders=skip_folders)
        file_stats_collector.generate_file_stats_csv()
        file_stats_collector.show_file_size_distribution()
        file_stats_collector.print_summary_stats()
        file_stats_collector.print_file_types()
        file_stats_collector.show_folder_size_distribution()
    """


    # Below this many folders, scanning serially is faster than starting a process pool
    _PARALLEL_MIN_FOLDERS = 32

    def __init__(
            self,
            root_folder,
            media_extensions: list = None,
            all_files=False,
            skip_folders: list=None,
            min_size=None,
            max_size=None,
            modified_after=None,
            modified_before=None,
            name_glob=None,
            name_regex=None,
            progress=None,
            verbose=True,
            exclude=None,
            ignore_file=True,
            max_files=None,
            max_depth=None,
            raise_errors=False
        ):
        # exclude: gitignore-style patterns (a list, or one string) for files and folders to leave out,
        #     e.g. ['*.tmp', 'build/'] (see Filing.ignore). Folders that match are never entered.
        # ignore_file: True (default) reads '<root_folder>/.filerignore' if it exists; a path reads that
        #     file instead (an error if it cannot be read); False/None reads none.
        # max_depth: levels of sub-folders to go into (0: root only). Default None: all of them.
        # max_files: safety stop; ScanLimitError if more files match. Default None: no limit.
        # raise_errors: raise FilerError when an operation fails, instead of printing a message
        #     (the default will become True in 2.0.0).
        # progress: function(stage, done, total) called while scanning (see Filing.progress).
        # verbose: set False to silence the informational messages printed while scanning.
        self.verbose = verbose
        self.raise_errors = raise_errors
        self.max_files, self.max_depth = max_files, max_depth
        self._progress = make_reporter(progress)
        # Filters (see Filing.filters.FileFilter) are applied during the scan, so files that do not
        # match are never stored. Sizes accept bytes or strings like '10MB'; times accept
        # datetime/date, a timestamp or an ISO string like '2026-11-09'.
        self.file_filter = FileFilter(
            min_size=min_size,
            max_size=max_size,
            modified_after=modified_after,
            modified_before=modified_before,
            name_glob=name_glob,
            name_regex=name_regex,
        )
        if media_extensions is None:
            media_extensions = ['.mp3', '.mp4', '.avi', '.mkv', '.jpg', '.jpeg', '.png', '.gif']
        if skip_folders is None:
            skip_folders = []
        self.root_folder = self.check_root_folder(root_folder)
        self.all_files = all_files
        self.skip_folders = skip_folders
        self.media_extensions = media_extensions
        self.ignore_rules = load_ignore_rules(self.root_folder, exclude, ignore_file)
        start = time.perf_counter()
        self.scan_errors = []  # ScanError for every folder or file that could not be read
        if self._uses_default_scan():
            try:
                self._records = self._scan_tree()
            except ScanLimitError:
                raise
            except Exception as e:
                self._records = []
                fail(self, f"Unexpected error occurred: {e}", e)
            self.total_files = len(self._records)
        else:
            if max_files is not None or max_depth is not None:
                raise ValueError("max_files and max_depth do not work with a subclass that replaces the scan")
            self._file_stats = self._gather_file_stats()
            self.total_files = len(self._file_stats)
            self.file_types = [stat["File Type"] for stat in self._file_stats]
        self._say(f"Gathered {self.total_files} file stats in {time.perf_counter() - start:.2f} seconds.")

    # Defaults for the lazy properties below (also for objects made without __init__)
    _records = None  # FileRecords, until file_stats is read
    _packed = None  # the same values as columns, afterwards
    _file_stats = None
    _file_types = None

    def _uses_default_scan(self):
        """False when a subclass replaced a part of the scan; it then runs exactly as before 1.8.0."""
        cls = type(self)
        return (cls.process_files is FileStatsCollector.process_files
                and cls._gather_file_stats is FileStatsCollector._gather_file_stats)

    def _say(self, message):
        """Print an informational message unless verbose is False."""
        if getattr(self, 'verbose', True):
            print(message)

    def get_styles(self):
        styles = f"""
body {{
    font-family: Arial, sans-serif;
    background: black;
}}

.container {{
    width: 80%;
    margin: auto;
    padding: 20px;
}}

table {{
    border-collapse: collapse;
    width: 100%;
    margin-bottom: 20px;
}}

th, td, p {{
    color: white;
}}

.root_foldername {{
    font-size: 18px;
    font-weight: bold;
    text-decoration:underline;
}}

th, td {{
    padding: 8px;
    text-align: left;
    border-bottom: 1px solid #ddd;
}}

/* th {{
    background-color: Black;
    
}} */

h1 {{
    text-align: center;
    font-size: 40px;
}}

h1, h2 {{
    font-family: sans-serif;
    color: red;
    text-decoration: underline;
}}

h2 {{
    font-size: 28px;
}}

/* Styles for summary statistics report */
.summary-table {{
    margin-bottom: 30px;
}}

/* Styles for file statistics report */
.file-stats-table {{
    margin-bottom: 30px;
}}

.datetime {{
    text-align: center;
    font-weight: bold;
    font-size: 18px;
}}

"""
        return styles

    def is_media_file(self, filename):
        """
        Check if a given filename has a valid media file extension.

        Args:
            filename (str): The name of the file to check.

        Returns:
            bool: True if the file has a valid media extension, False otherwise.
        """
        return filename.lower().endswith(tuple(ext.lower() for ext in self.media_extensions))

    def check_root_folder(self, folder):
        """
        Check if the specified root folder exists; raise an error if it doesn't.

        Args:
            folder (str): The root folder to check.

        Raises:
            FileNotFoundError: If the specified root folder does not exist.
        """
        if os.path.exists(folder):
            return folder
        else:
            raise FileNotFoundError(f"Folder '{folder}' doesn't exist.")
        
    def get_root_folder():
        """
        Prompt the user for the root folder path and validate it.
        """
        while True:
            root_folder = input("Enter the root folder path to gather information: ").strip()
            if os.path.exists(root_folder) and os.path.isdir(root_folder):
                return root_folder
            else:
                print("Error: Invalid folder path. Please enter a valid existing folder path: ")

    def get_skip_folders():
        """
        Prompt the user for skip folders and split them into a list.
        """
        skip_folders_input = input("Enter folders to skip separated by commas (if any): ").strip()
        return [folder.strip() for folder in skip_folders_input.split(',')]

    def get_all_files():
        """
        Prompt the user whether to gather information for all files.
        """
        all_files_input = input("Gather information for all files? (yes/no): ").strip().lower()
        return all_files_input == 'yes'

    @staticmethod
    def format_size(size):
        """
        Format file size in a human-readable format.

        Args:
            size (float): The size of the file in bytes.

        Returns:
            str: The formatted file size with appropriate units (B, KB, MB, GB, TB).
        """
        for unit in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
            if size < 1024.0:
                break
            size /= 1024.0
        return "{:.2f} {}".format(size, unit)

    def process_files(self, foldername, all_files, media_extensions, format_size, file_filter=None):
        """
        Process files within a folder and collect file statistics.

        Args:
            foldername (str): Path of the folder to process.
            all_files (bool): Flag indicating whether to collect statistics for all files or only media files.
            is_media_file (function): Function to check if a file is a media file.
            format_size (function): Function to format file size.

        Returns:
            list: A list of dictionaries containing file statistics.
        """
        if file_filter is None:
            file_filter = getattr(self, 'file_filter', None)
        return self._scan_folder(foldername, all_files, media_extensions, format_size, file_filter)

    @staticmethod
    def _scan_folder(foldername, all_files, media_extensions, format_size, file_filter=None):
        """Worker behind process_files. Static, so a process pool only has to send plain data."""
        folder_stats = []
        extensions = tuple(ext.lower() for ext in media_extensions)
        try:
            with os.scandir(foldername) as entries:
                for entry in entries:
                    if entry.is_file():
                        filename = entry.name
                        lowered = filename.lower()
                        if all_files or lowered.endswith(extensions):
                            if file_filter is not None and not file_filter.name_ok(filename):
                                continue  # rejected by name: no stat call needed
                            stat_info = entry.stat()
                            if file_filter is not None and not file_filter.stat_ok(stat_info.st_size, stat_info.st_mtime):
                                continue
                            folder_stats.append({
                                'File Name': filename,
                                'File Type': os.path.splitext(lowered)[1],
                                'File Size (Bytes)': stat_info.st_size,
                                'File Size (Human Readable)': format_size(stat_info.st_size),
                                'Creation Date': FileStatsCollector.format_timestamp(FileStatsCollector.get_creation_timestamp(stat_info)),
                                'Modification Date': FileStatsCollector.format_timestamp(stat_info.st_mtime),
                                'Source Folder': foldername
                            })
        except Exception as e:
            print(f"Error gathering file stats in folder '{foldername}': {e}")
        return folder_stats
    
    @staticmethod
    def get_creation_timestamp(stat_info):
        """
        Return the creation time of a stat result as a timestamp.
        Uses st_birthtime when the platform/Python provides it (Python 3.12+ on Windows,
        macOS, BSD) and falls back to st_ctime (creation time on older Windows Pythons).
        """
        birth = getattr(stat_info, 'st_birthtime', None)
        return stat_info.st_ctime if birth is None else birth

    @staticmethod
    def format_timestamp(timestamp):
        """Format a timestamp as 'YYYY-MM-DD HH:MM:SS' (local time)."""
        return datetime.fromtimestamp(timestamp).isoformat(sep=' ', timespec='seconds')

    @staticmethod
    def _split_skip_folders(skip_folders):
        """See Filing.scan.split_skip_folders."""
        return split_skip_folders(skip_folders)

    @staticmethod
    def walk_with_scandir(root, skip_folders=None, ignore=None):
        """
        Yield every folder under root (including root) without descending into skipped folders.

        Each skip_folders entry is matched exactly, not as a substring:
          - a plain name (e.g. '.git') skips every folder with exactly that name (the root
            folder itself is never skipped by name);
          - a path (contains a path separator or drive, e.g. the destination folder) skips
            that folder and everything below it.
        Matching ignores case on Windows. Empty entries are ignored.
        ignore: optional IgnoreRules; folders they ignore (judged by their path below root) are not entered.
        A Windows junction that leads back into the tree is not followed, so no folder is yielded twice.
        """
        skip_names, skip_paths = FileStatsCollector._split_skip_folders(skip_folders)

        def skipped(path):
            return bool(skip_paths) and os.path.normcase(os.path.abspath(path)) in skip_paths

        if skipped(root):
            return
        places = RealFolders(root)
        stack = [(root, "", None)]
        while stack:
            folder, rel, real = stack.pop()
            yield folder
            children = []
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False):
                            child = rel + "/" + entry.name if rel else entry.name
                            if (os.path.normcase(entry.name) in skip_names or skipped(entry.path)
                                    or (ignore is not None and ignore.dir_ignored(child))):
                                continue
                            children.append((entry.path, child, _is_junction(entry)))
            except PermissionError:
                pass
            except OSError:  # e.g. a junction to a drive that is gone: reported when its files are read
                if folder == root:
                    raise
            stack.extend(places.select(children, real))

    def _scan_tree(self):
        """
        Walk the tree once (see Filing.scan) and return compact FileRecords, in the same order as listing all
        folders first and then reading each of them. What could not be read goes to self.scan_errors.
        """
        progress = self._progress
        birth = self.get_creation_timestamp
        custom = {} if birth is _default_creation_timestamp else {
            "created_ns": lambda info: round(birth(info) * 1e9)}  # a subclass chose another creation time
        scanner = Scanner(None if self.all_files else tuple(ext.lower() for ext in self.media_extensions),
                          self.skip_folders, self.ignore_rules, self.file_filter, max_files=self.max_files, max_depth=self.max_depth, **custom)
        records = []
        folders = 0
        self._say("Gathering folders....")
        for listing in scanner.walk(self.root_folder):
            folders += 1
            progress(STAGE_SCAN, folders, None)
            records.extend(listing.files)
            for error in listing.errors:
                self.scan_errors.append(error)
                if error.kind != "permission":  # a folder we may not list is skipped quietly
                    print(f"Error gathering file stats in folder '{error.folder}': {error.message}")
        progress(STAGE_SCAN, folders, folders)
        progress(STAGE_READ, folders, folders)
        self._say(f"Total folders found: {folders}")
        return records

    def _to_dicts(self, records):
        format_size, format_timestamp = self.format_size, self.format_timestamp
        return [record.to_dict(format_size, format_timestamp) for record in records]

    @property
    def file_stats(self):
        """The scanned files as a list of plain dicts. Made the first time it is read, then kept."""
        if self._file_stats is None:
            if self._records is None:
                self._file_stats = self._to_dicts(self.records)
            else:
                # Keep the exact values as plain columns and free each record once its dict is made, so
                # reading file_stats needs hardly more memory than it did when only dicts existed
                records, self._records = self._records, None
                self._packed = ([r.folder for r in records], [r.name for r in records], [r.size for r in records],
                                array("q", [r.mtime_ns for r in records]), array("q", [r.created_ns for r in records]))
                format_size, format_timestamp = self.format_size, self.format_timestamp
                stats = []
                records.reverse()
                while records:
                    stats.append(records.pop().to_dict(format_size, format_timestamp))
                self._file_stats = stats
        return self._file_stats

    @file_stats.setter
    def file_stats(self, value):
        self._file_stats = value

    @property
    def records(self):
        """
        The scanned files as FileRecords (exact size and times as numbers): a tuple that reflects the scan,
        even if file_stats was changed afterwards. Uses much less memory than file_stats.
        If a subclass overrides process_files, times are only exact to the second.
        """
        if self._records is not None:
            return tuple(self._records)
        if self._packed is not None:
            return tuple(map(FileRecord, *self._packed))
        return tuple(FileRecord.from_dict(stat) for stat in self._file_stats or [])

    def query(self, predicate=None, *, extensions=None, kinds=None, **filters):
        """
        Pick from the scanned files without reading the disk again. Returns a list of FileRecords.

        predicate: function(FileRecord) -> True to include it.
        extensions, kinds: e.g. ['.pdf', '.dwg'], ['Documents'] (with both, either may match).
        filters: min_size, max_size, modified_after, modified_before, name_glob, name_regex.
        Everything given must match.
        """
        file_filter = FileFilter(**filters)
        endings = None
        if extensions is not None or kinds is not None:
            endings = (_clean_extensions(extensions or ())) + (_kind_extensions(kinds) if kinds is not None else ())
        return [r for r in self.records
                if (endings is None or r.name.lower().endswith(endings))
                and (not file_filter.active or (file_filter.name_ok(r.name) and file_filter.stat_ok(r.size, r.mtime_ns / 1e9)))
                and (predicate is None or predicate(r))]

    def summary(self):
        """
        Totals of the scan as plain data (nothing is printed): total_files, total_folders (with files),
        total_size, average_size, largest (path or None), and by_extension and by_kind, each
        {name: {'files': n, 'size': bytes}} with the most files first.
        """
        records = self.records
        total = sum(r.size for r in records)

        def grouped(name_of):
            groups = {}
            for record in records:
                group = groups.setdefault(name_of(record), {"files": 0, "size": 0})
                group["files"] += 1
                group["size"] += record.size
            return dict(sorted(groups.items(), key=lambda item: (-item[1]["files"], item[0])))

        return {
            "total_files": len(records),
            "total_folders": len({r.folder for r in records}),
            "total_size": total,
            "average_size": total / len(records) if records else 0,
            "largest": max(records, key=lambda r: r.size).path if records else None,
            "by_extension": grouped(lambda r: r.extension),
            "by_kind": grouped(lambda r: r.kind),
        }

    @property
    def file_types(self):
        """The extension of every scanned file."""
        if self._file_types is None:
            self._file_types = [record.extension for record in self.records]
        return self._file_types

    @file_types.setter
    def file_types(self, value):
        self._file_types = value

    def _process_task(self, task):
        """process_files for one task; used by the process pool only when a subclass overrides process_files."""
        return self.process_files(*task)

    def _gather_file_stats(self):
        """
        Scan the root folder for media files, collect file statistics, and return the obtained statistics.

        Returns:
            list: A list of dictionaries containing file statistics.
        """
        all_files = self.all_files
        file_stats = []

        try:
            if type(self).process_files is FileStatsCollector.process_files:
                return self._to_dicts(self._scan_tree())  # the normal case: one pass over the tree
            self._say(f"Gathering folders....")
            progress = self._progress
            folder_list = []
            for folder in self.walk_with_scandir(self.root_folder, self.skip_folders, self.ignore_rules):
                folder_list.append(folder)
                progress(STAGE_SCAN, len(folder_list), None)
            progress(STAGE_SCAN, len(folder_list), len(folder_list))
            self._say(f"Total folders found: {len(folder_list)}")
            tasks = [(folder, all_files, self.media_extensions, self.format_size) for folder in folder_list]
            total = len(tasks)
            file_filter = self.file_filter if self.file_filter.active else None
            folder_stats_lists = []
            if total < self._PARALLEL_MIN_FOLDERS:
                # Starting worker processes costs more than scanning a few folders
                for task in tasks:
                    folder_stats_lists.append(self.process_files(*task))
                    progress(STAGE_READ, len(folder_stats_lists), total)
            else:
                chunksize = max(1, min(256, total // ((os.cpu_count() or 1) * 4)))
                if type(self).process_files is FileStatsCollector.process_files:
                    # Workers get plain data only (never the collector itself, which may hold callbacks)
                    worker, worker_tasks = _scan_task, [task + (file_filter,) for task in tasks]
                else:
                    worker, worker_tasks = self._process_task, tasks  # a subclass changed process_files
                with Pool() as pool:
                    for folder_stats in pool.imap(worker, worker_tasks, chunksize=chunksize):
                        folder_stats_lists.append(folder_stats)
                        progress(STAGE_READ, len(folder_stats_lists), total)
            file_stats = [file_stat for folder_stats in folder_stats_lists for file_stat in folder_stats]
            if self.ignore_rules is not None:
                rules, root = self.ignore_rules, self.root_folder
                file_stats = [s for s in file_stats if not rules.file_ignored(
                    os.path.relpath(os.path.join(s['Source Folder'], s['File Name']), root).replace(os.sep, "/"))]
            self._say(len(folder_stats_lists))
        except Exception as e:
            file_stats = []
            fail(self, f"Unexpected error occurred: {e}", e)
            return file_stats

        return file_stats
    
    def _create_empty_csv(self, csv_file_path):
        """
        Creates an empty CSV file with the standard fieldnames.
        """
        fieldnames = ['File Name', 'File Type', 'File Size (Bytes)', 'File Size (Human Readable)',
                      'Creation Date', 'Modification Date', 'Source Folder']
        try:
            with open(csv_file_path, 'w', newline='', encoding='utf-8') as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
            print(f"\nEmpty File Stats CSV file generated: {csv_file_path}")
        except Exception as e:
            fail(self, f"Error generating empty file stats CSV: {e}", e)
    
    @staticmethod
    def get_file_stats(file_path):
        """
        Collects and returns statistics for a given file path.
        
        Args:
            file_path (str): The path to the file for which statistics are to be collected.
            
        Returns:
            list: A list containing a dictionary with the file's statistics.
        """
        file_stats = []
        try:
            filename = os.path.basename(file_path)
            foldername = os.path.dirname(file_path)
            file_stat = os.stat(file_path)
            file_stats.append({
                'File Name': filename,
                'File Type': os.path.splitext(filename)[1].lower(),
                'File Size (Bytes)': file_stat.st_size,
                'File Size (Human Readable)': FileStatsCollector.format_size(file_stat.st_size),
                'Creation Date': FileStatsCollector.format_timestamp(FileStatsCollector.get_creation_timestamp(file_stat)),
                'Modification Date': FileStatsCollector.format_timestamp(file_stat.st_mtime),
                'Source Folder': foldername
            })
            # print(file_stats)
            return file_stats
        except Exception as e:
            print(f"An Exception Occurred in get_file_stats: {e}")
    
    @staticmethod
    def sort_by_key(file_stats, key, case_sense=True, reverse=False):
        """
        Sorts the list of dictionaries by the specified key.

        Parameters:
            file_stats (list): The list of dictionaries to be sorted.
            key (str): The key by which to sort the dictionaries.
            case_sense (bool): To Sort My Case Sensitivity
            reverse (bool, optional): Whether to sort in reverse order. Defaults to False.

        Returns:
            list: The sorted list of dictionaries.
        """
        try:
            return sorted(
                file_stats, 
                key=lambda x: (
                x[key] if case_sense or not isinstance(x[key], str) else str(x[key]).lower()
            ), 
                reverse=reverse)
        except KeyError:
            print(f"Key '{key}' not found in file_stats dictionaries.")
            return file_stats
        except Exception as e:
            print(f"An error occurred while sorting by key '{key}': {e}")
            return file_stats

    def generate_file_stats_html(self, html_path=None, confirm=True):
        """
        Generate a pretty HTML report of file statistics.

        Parameters:
            html_path (str): Where to save the report (default: in the root folder).
            confirm (bool): For more than 1500 files a question is asked first (memory use);
                pass False to skip the question (e.g. in scripts).
        """
        if not self.file_stats:
            print("NO Data FOUND: Nothing To Create Html of")
            return -1

        if confirm and len(self.file_stats) > 1500:
            user_input = input("Warning: Generating HTML report for a large number of files can consume a significant amount of memory. Do you want to continue? (yes/no): ").strip().lower()
            if user_input != 'yes':
                print("HTML report generation aborted.")
                return

        html_content = f"""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>File Statistics Report</title>
            <!--<link rel="stylesheet" href="styles.css">  Link to external CSS file -->
            <style>
            { self.get_styles() }
            </style>
        </head>
        <body>
            <h1>File Statistics Report</h1>
            <p class="datetime">Generated on: { datetime.now().strftime("%d-%b-%Y %H:%M:%S") }</p>
            <table>
                <tr>
                    <th>File Name</th>
                    <th>File Type</th>
                    <th>File Size (Bytes)</th>
                    <th>File Size (Human Readable)</th>
                    <th>Creation Date</th>
                    <th>Modification Date</th>
                    <th>Source Folder</th>
                </tr>
        """
        file_stats = self.sort_by_key(self.file_stats, "File Size (Bytes)", reverse=True)
        for stat in file_stats:
            html_content += f"""
                <tr>
                    <td>{stat['File Name']}</td>
                    <td>{stat['File Type']}</td>
                    <td>{stat['File Size (Bytes)']}</td>
                    <td>{stat['File Size (Human Readable)']}</td>
                    <td>{stat['Creation Date']}</td>
                    <td>{stat['Modification Date']}</td>
                    <td>{stat['Source Folder']}</td>
                </tr>
            """

        html_content += """
            </table>
        </body>
        </html>
        """

        # Writing HTML content to a file
        html_file_name = f'{os.path.basename(self.root_folder)}_file_stats_report.html'
        html_file_path = os.path.join(self.root_folder, html_file_name) if html_path is None else html_path
        try:
            with open(html_file_path, 'w', encoding='utf-8') as html_file:
                html_file.write(html_content)
            print(f"\nHTML report generated: {html_file_path}")
        except Exception as e:
            fail(self, f"Error generating HTML report: {e}", e)

    def generate_file_stats_csv(
            self, 
            csv_path=None,
            sort_by="File Name",
            allow_empty=False
        ):
        """
        Generate a CSV file containing detailed statistics of media files or all files.
        Parameters:
            csv_path (str): Optonal Path to save the stats csv in. Default will be the root folder with current datetime
            sort_by (str): Key to sort the values of the dict by default is "File Name"
            allow_empty (bool): If True and no files were found, still create a CSV containing
                only the header row (returns 0). If False, nothing is created (returns -1).
        """
        if not self.file_stats and not allow_empty:
            print("NO Data FOUND: Nothing To Create Csv of")
            return -1

        root_folder_basename = os.path.basename(os.path.normpath(self.root_folder))

        if not root_folder_basename:  # Handle drive letters
            drive_letter = self.root_folder.split(":")[0]
            root_folder_basename = f"Drive_{drive_letter}"

        current_time= datetime.now().strftime('%Y%m%d_%H%M%S')
        csv_file_name = f'{root_folder_basename}_files_stats_{current_time}.csv'
        csv_file_path = os.path.join(self.root_folder, csv_file_name) if csv_path is None else csv_path

        if not self.file_stats:
            self._create_empty_csv(csv_file_path)
            return 0

        try:
            with open(csv_file_path, 'w', newline='', encoding='utf-8') as csvfile:
                fieldnames = ['File Name', 'File Type', 'File Size (Bytes)', 'File Size (Human Readable)',
                              'Creation Date', 'Modification Date', 'Source Folder']
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)

                writer.writeheader()
                file_stats = self.sort_by_key(self.file_stats, sort_by)
                for stat in file_stats:
                    writer.writerow({
                        'File Name': stat['File Name'],
                        'File Type': stat['File Type'],
                        'File Size (Bytes)': stat['File Size (Bytes)'],
                        'File Size (Human Readable)': stat['File Size (Human Readable)'],
                        'Creation Date': stat['Creation Date'],
                        'Modification Date': stat['Modification Date'],
                        'Source Folder': stat['Source Folder']
                    })

            print(f"\nFile Stats CSV file generated: {csv_file_path}")
        except Exception as e:
            fail(self, f"Error generating file stats CSV: {e}", e)

    def generate_difference_file_csv(self, csv_path, output_path=None, only_diff=False, sort_by="File Name"):
        """
        Generate a difference CSV file comparing current file stats with an existing CSV,
        and optionally only include different files.

        Parameters:
        - csv_path (str): Path to the existing CSV file.
        - output_path (str): Path to Store the Difference in File Data. If None the difference is Stored in existing csv.
        - only_diff (bool): If True, only include files that are 'Modified', 'New', or 'Deleted'.
        """
        if not self.file_stats:
            print("NO Data FOUND: Nothing To Create Csv of")
            return -1

        if not os.path.exists(csv_path):
            print(f"N0 Previous record FOUND at {csv_path}. Generating a new CSV file.")
            self.generate_file_stats_csv(csv_path)
            return

        if output_path is None:
            warnings.warn(f"{csv_path} is about to be replaced by the comparison. Pass output_path to keep it; "
                          "from Filer 2.0.0 it will never be replaced", DeprecationWarning, stacklevel=2)

        try:
            existing_files = self.get_existing_csvdata(csv_path)

            difference_data = self.sort_by_key(self._compare_file_stats(existing_files, only_diff=only_diff), sort_by)

            root_folder_basename = os.path.basename(self.root_folder)
            current_time = datetime.now().strftime('%Y%m%d_%H%M%S')
            difference_csv_name = f'{root_folder_basename}_difference_{current_time}.csv'
            difference_csv_path = os.path.join(self.root_folder, difference_csv_name) if output_path is not None else csv_path

            with open(difference_csv_path, 'w', newline='', encoding='utf-8') as csvfile:
                fieldnames = ['File Name', 'File Type', 'File Size (Bytes)', 'File Size (Human Readable)',
                            'Creation Date', 'Modification Date', 'Source Folder', 'Tag']
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                for data in difference_data:
                    writer.writerow(data)

            print(f"\nDifference CSV file generated: {difference_csv_path}")

        except Exception as e:
            fail(self, f"Error generating difference CSV: {e}", e)

    def _compare_file_stats(self, existing_files, only_diff=False):
        """
        Compare the current file stats with existing file stats (rows of a CSV report).
        Kept for the difference CSV; use compare() / compare_with_csv() for the public form.

        Parameters:
        - existing_files (dict): files from the existing CSV with full paths as keys.
        - only_diff (bool): If True, return only the files that are 'Modified', 'New', or 'Deleted'.

        Returns:
        - list: A list of dictionaries containing file stats and a 'Tag' indicating the status.
        """
        changes = compare_snapshots(existing_files, self.file_stats, only_diff=only_diff)
        return [change.as_row() for change in changes]

    def compare(self, other, only_diff=False, **options):
        """
        Compare this scan (the newer state) with an older one, without reading any file.

        Parameters:
            other: the older state: another FileStatsCollector, or a list of file records.
            only_diff (bool): leave out files that are unchanged.
            options: detect_moves=True, compare=("size", "mtime") (see compare_snapshots).

        Returns:
            list of Change (tags: Same, Modified, New, Deleted, Moved), see Filing.compare.
        """
        older = other.file_stats if isinstance(other, FileStatsCollector) else other
        return compare_snapshots(older, self.file_stats, only_diff=only_diff, **options)

    def compare_with_csv(self, csv_path, only_diff=False, **options):
        """
        Compare this scan with a CSV report written earlier by generate_file_stats_csv.
        Returns the changes instead of writing a file (see compare()).

        Raises:
            FileNotFoundError: the CSV does not exist.
            ValueError: the CSV is not a Filer report (missing columns) or has invalid values.
        """
        return self.compare(self._read_csv_rows(csv_path), only_diff=only_diff, **options)

    @staticmethod
    def _read_csv_rows(csv_path):
        if not os.path.exists(csv_path):
            raise FileNotFoundError(f"File {csv_path} doesn't exists")
        with open(csv_path, 'r', encoding='utf-8', newline='') as csvfile:
            return list(csv.DictReader(csvfile))

    def get_existing_csvdata(self, csv_path):
        existing_files = {}
        for row in self._read_csv_rows(csv_path):
            existing_files[os.path.join(row['Source Folder'], row['File Name'])] = row
        return existing_files


    def show_file_size_distribution(self):
        """
        Display the distribution of file sizes.
        """
        size_ranges = {
            '0-1KB': (0, 1024),
            '1KB-100KB': (1024, 1024 * 100),
            '100KB-1MB': (1024 * 100, 1024 * 1024),
            '1MB-10MB': (1024 * 1024, 1024 * 1024 * 10),
            '10MB-100MB': (1024 * 1024 * 10, 1024 * 1024 * 100),
            '100MB+': (1024 * 1024 * 100, 1024 * 1024 * 500),
            '500MB+': (1024 * 1024 * 500, float('inf')) 
        }

        size_distribution = {size_range: 0 for size_range in size_ranges}

        for stat in self.file_stats:
            file_size = stat['File Size (Bytes)']

            for size_range, (min_size, max_size) in size_ranges.items():
                if min_size <= file_size < max_size:
                    size_distribution[size_range] += 1
                    break

        print("\nFile Size Distribution (No Files Moved):")
        for size_range, count in size_distribution.items():
            print(f"{size_range}: {count}")

    def get_folder_size_distribution(self):
        """
        Get the distribution of folder sizes based on the total size of files contained within each folder.

        Returns:
            dict: A dictionary containing the folder paths as keys and their corresponding total size as values in Bytes.
        """
        folder_sizes = {} 

        for stat in self.file_stats:
            folder_path = stat['Source Folder']
            file_size = stat['File Size (Bytes)']

            folder_sizes[folder_path] = folder_sizes.get(folder_path, 0) + file_size

        return folder_sizes
    
    def show_folder_size_distribution(self):
        folder_size = self.get_folder_size_distribution()
        print("\nFolders Size Distribution: ")
        for folder, size in folder_size.items():
            print(f"{folder} --> {self.format_size(size)}")



    def get_file_typedist(self):
        """
        Get the distribution of file types in the file statistics.

        Returns:
            Counter: A Counter object containing the count of each file type.
        """
        file_types = Counter(self.file_types)
        return file_types

    def get_folders_info(self):
        """
        Get information about the distribution of files across folders.

        Returns:
            Counter: A Counter object containing the count of files in each folder.
        """
        folder_info = Counter([stat['Source Folder'] for stat in self.file_stats])
        return folder_info

    
    def print_file_types(self):
        file_types = self.get_file_typedist()
        print("\nFile Types Distribution: ")
        for file, count in file_types.items():
            print(file, "-->", count)
    
    def generate_summary_html(self, html_path=None):
        """
        Generate an HTML summary report based on the provided summary statistics, file type statistics,
        and folder file counts.

        Args:
            html_path (str, optional): Path to save the HTML report. If not provided, the report will be saved in the root folder.
        """
        if not len(self.file_stats):
            print("NO Data FOUND: Nothing To Create Html of")
            return -1
        total_files, total_folders, total_size, avg_size, most_occurring_file_type = self.get_summary_stats()
        file_type_stats = sorted(self.get_file_typedist().items(), key=lambda x: x[1], reverse=True)
        folder_file_counts = sorted(self.get_folders_info().items(), key=lambda x: x[1], reverse=True)
        folder_size = self.get_folder_size_distribution()

        # HTML Code For File Statistics Table
        file_type_table = "<table><tr><th>File Type</th><th>Count</th></tr>"
        for file_type, counts in file_type_stats:
            file_type_table += f"<tr><td>{file_type}</td><td>{counts}</td></tr>\n\t"
        file_type_table += "</table>"

        folder_file_counts_table = "<table><tr><th>Folder</th><th>File Count</th><th>Size</th></tr>"
        for folder, files in folder_file_counts:
            if len(folder) > 20:
                folder_splitted = folder.split("\\")
                abbreviated_folder = folder_splitted[0] + "\\...." + "\\".join(folder_splitted[-2:])
            else:
                abbreviated_folder = folder
            folder_file_counts_table += f"<tr><td>{abbreviated_folder}</td><td>{files}</td><td>{self.format_size(folder_size[folder])}</td></tr>\n\t"
        folder_file_counts_table += "</table>"

        html_content = f"""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>Summary Statistics Report</title>
            <!--<link rel="stylesheet" href="styles.css">  Link to external CSS file -->
            <style>
            { self.get_styles() }
            </style>
        </head>
        <body>
            <div class="container">
                <h1>Summary Statistics {" (Media Files)" if not self.all_files else ""}</h1>
                <p class="datetime">Generated on: { datetime.now().strftime("%d-%b-%Y %H:%M:%S") }</p>
                <p class="root_foldername">Stats For Folder: {self.root_folder}</p>
                <table>
                    <tr><th>Total Files</th><td>{total_files}</td></tr>
                    <tr><th>Total Folders (With Files)</th><td>{total_folders}</td></tr>
                    <tr><th>Total Size</th><td>{self.format_size(total_size)}</td></tr>
                    <tr><th>Average Size</th><td>{self.format_size(avg_size)}</td></tr>
                    <tr><th>Most Occurring File Type</th><td>{most_occurring_file_type}</td></tr>
                </table>

                <h2>File Type Statistics</h2>
                {file_type_table}

                <h2>Folder File Counts</h2>
                {folder_file_counts_table}
            </div>
        </body>
        </html>
        """

        html_file_name = f'{os.path.basename(self.root_folder)}_summary_stats_report.html'
        html_file_path = os.path.join(self.root_folder, html_file_name) if html_path is None else html_path
        try:
            with open(html_file_path, 'w', encoding='utf-8') as html_file:
                html_file.write(html_content)
            print(f"\nSummary HTML report generated: {html_file_path}")
        except Exception as e:
            fail(self, f"Error generating Summary HTML report: {e}", e)




    def get_summary_stats(self):
        try:
            total_files = len(self.file_stats)
            if not total_files:
                print("No Files To Show Summary of. ^<>^")
                return 0, 0, 0, 0.0, None
            total_size = sum(stat['File Size (Bytes)'] for stat in self.file_stats)
            avg_size = total_size / total_files if total_files > 0 else 0

            file_types = [stat['File Type'] for stat in self.file_stats]
            most_occurring_file_type = max(set(file_types), key=file_types.count)

            self.unique_folders = set(stat['Source Folder'] for stat in self.file_stats)
            total_folders = len(self.unique_folders)
            return total_files, total_folders, total_size, avg_size, most_occurring_file_type
        except Exception as e:
            fail(self, f"An Exception Occurred {e} in get_summary_stats", e)


    def print_summary_stats(self):
        """
        Print a summary of file statistics, including total files, total average size, most occurring file type, and total size.
        """
        try:
            if not len(self.file_stats):
                print("Nothing To Create Html of")
                return -1
            total_files, total_folders, total_size, avg_size, most_occurred = self.get_summary_stats()
            summary_stats = f"""
Summary Stats:
Total Files: {total_files}
Total Folders (With Files): {total_folders}
Total Size: {self.format_size(total_size)}
Average Size: {self.format_size(avg_size)}
Most Occurring File Type: {most_occurred}
"""
            print(summary_stats)
        except Exception as e:
            fail(self, f"Error printing summary stats: {e}", e)

_default_creation_timestamp = FileStatsCollector.get_creation_timestamp


def _scan_task(task):
    """Process-pool worker: scan one folder. task = (folder, all_files, extensions, format_size, file_filter)."""
    return FileStatsCollector._scan_folder(*task)


if __name__ == "__main__":
    filer = FileStatsCollector(r"Filer\tests\have_files", media_extensions=[".csv", ".txt", ".py", ".html", ".json", ".xml", ".log", ".md", ".yaml", ".yml", ".ini", ".config", ".conf", ".cfg", ".bat", ".sh", ".ps1", ".psm1", ".psd1", ".ps1xml", ".pssc", ".pssc", ".psh", ".psh", ".psc1", ".psc2", ".pfx", ".cer", ".crt", ".key", ".pem", ".pub", ".der", ".csr", ".p12", ".p7b", ".p7c", ".p7r", ".p7s", ".jks", ".keystore", ".bks", ".bks", ".jceks", ".p8", ".p8", ".asc", ".gpg", ".pgp", ".sig", ".md5", ".sha1", ".sha256", ".sha512", ".sha3"])
    # print(filer.total_files)
    # filer.generate_file_stats_csv(r"E:\Text\Testing_files.csv")
    filer.show_folder_size_distribution()
    filer.print_file_types()
    # filer.generate_difference_file_csv(r"Filer\Filing\tests\have_files\Testing_files.csv", output_path="Same")
    # filer.generate_file_stats_html(r"E:\Text\Testing_files.html")