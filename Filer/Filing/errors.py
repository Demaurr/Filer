"""
Filer's own exceptions. `except FilerError` catches all of them.

Each one is also the built-in type that was raised before 1.8.0 (ValueError or FileNotFoundError), so
existing `except` clauses keep working.
"""


class FilerError(Exception):
    """Base of all Filer errors. Raised directly for failed reports and moves when raise_errors=True."""


class UnsafePathError(FilerError, ValueError):
    """A path is not allowed: it leaves the permitted folders or has a form that is not safe to use."""


class JournalError(FilerError, ValueError):
    """An undo journal cannot be used."""


class NoJournalError(FilerError, FileNotFoundError):
    """There is no journal to undo."""


class CacheError(FilerError, ValueError):
    """A hash cache cannot be used as asked."""


class SnapshotError(FilerError, ValueError):
    """A snapshot cannot be saved, or a file is not a valid snapshot."""


class ScanLimitError(FilerError):
    """A scan found more files than max_files allows. No partial result is returned."""
