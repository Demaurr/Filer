"""
Change notifications from Windows, used by Filing.watch. Standard library only (ctypes); reads nothing but events.

    events = FolderEvents(r"D:\\Work")      # OSError if this folder cannot be watched
    events.read()                          # ([(action, path below the folder), ...], lost), without waiting
    events.close()

lost is True if Windows had to drop events because too many came at once; the folder must then be looked at.
"""
from __future__ import annotations

import os

__all__ = ["FolderEvents", "can_notify", "APPEARED", "OTHER"]

APPEARED, OTHER = "appeared", "other"  # created, or renamed to this name; anything else

if os.name == "nt":
    import ctypes
    import struct
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

    def _function(name, result, *arguments):
        function = getattr(_kernel32, name)
        function.restype, function.argtypes = result, arguments
        return function

    _create_file = _function("CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _read_changes = _function("ReadDirectoryChangesW", wintypes.BOOL, wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                              wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, ctypes.POINTER(_Overlapped), wintypes.LPVOID)
    _get_result = _function("GetOverlappedResult", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_Overlapped),
                            ctypes.POINTER(wintypes.DWORD), wintypes.BOOL)
    _cancel = _function("CancelIoEx", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_Overlapped))
    _close_handle = _function("CloseHandle", wintypes.BOOL, wintypes.HANDLE)
    _volume_of = _function("GetVolumePathNameW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    _drive_type = _function("GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)

    _volume_name = _function("GetVolumeNameForVolumeMountPointW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.LPWSTR,
                             wintypes.DWORD)
    _device_control = _function("DeviceIoControl", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                wintypes.LPVOID)

    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _LIST_DIRECTORY, _SHARE_ALL, _OPEN_EXISTING = 0x1, 0x7, 3
    _BACKUP_SEMANTICS, _OVERLAPPED_IO = 0x02000000, 0x40000000
    _WANTED = 0x1 | 0x2 | 0x8 | 0x10 | 0x40  # file name, folder name, size, last write, creation
    _LOCAL_DRIVES = (3, 6)  # fixed, RAM disk
    _QUERY_PROPERTY, _BUS_TYPE, _USB = 0x2D1400, slice(28, 32), 7  # in the answer, a STORAGE_DEVICE_DESCRIPTOR
    _INCOMPLETE, _ABORTED, _TOO_MANY = 996, 995, 1022
    _BUFFER_SIZE = 512 * 1024

    def _on_usb(volume):
        """
        True if the volume ('H:\\', or a folder where a drive is mounted) is connected by USB: Windows calls USB
        hard disks fixed drives. Asks the device only, reads no files, and needs no administrator rights.
        """
        name = ctypes.create_unicode_buffer(64)  # \\?\Volume{...}\
        if not _volume_name(volume, name, len(name)):
            return False
        handle = _create_file(name.value.rstrip("\\"), 0, _SHARE_ALL, None, _OPEN_EXISTING, 0, None)
        if handle == _INVALID_HANDLE:
            return False
        try:
            query, answer, size = (wintypes.DWORD * 3)(), ctypes.create_string_buffer(1024), wintypes.DWORD()
            if not _device_control(handle, _QUERY_PROPERTY, query, ctypes.sizeof(query), answer, len(answer),
                                   ctypes.byref(size), None):
                return False
            return size.value >= _BUS_TYPE.stop and int.from_bytes(answer.raw[_BUS_TYPE], "little") == _USB
        finally:
            _close_handle(handle)


def can_notify(path):
    """
    True if Windows reports changes below path reliably: on a local drive that is not removable. Network drives
    may leave changes out, and watching a USB drive this way would keep it from being ejected.
    """
    if os.name != "nt":
        return False
    path = os.path.realpath(path)
    volume = ctypes.create_unicode_buffer(len(path) + 2)
    if not _volume_of(path, volume, len(volume)) or _drive_type(volume.value) not in _LOCAL_DRIVES:
        return False
    return not _on_usb(volume.value)


class FolderEvents:
    """The changes in one folder and everything below it, collected by Windows from now on."""

    def __init__(self, path):
        if os.name != "nt":
            raise OSError("change notifications need Windows")
        self._path = path
        self._handle = None
        self._identity = self._identify()
        handle = _create_file(os.path.abspath(path), _LIST_DIRECTORY, _SHARE_ALL, None, _OPEN_EXISTING,
                              _BACKUP_SEMANTICS | _OVERLAPPED_IO, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle
        self._buffer = (wintypes.DWORD * (_BUFFER_SIZE // 4))()  # must be aligned
        self._overlapped = _Overlapped()
        self._waiting = False  # True while Windows may write to the buffer
        try:
            self._request()
        except OSError:
            self.close()
            raise

    def _identify(self):
        info = os.stat(self._path)
        return info.st_dev, info.st_ino

    def still_there(self):
        """False if the path is gone or is another folder now (this object would go on watching the old one)."""
        try:
            return self._identify() == self._identity
        except OSError:
            return False

    def _request(self):
        self._overlapped = _Overlapped()
        if not _read_changes(self._handle, self._buffer, _BUFFER_SIZE, True, _WANTED, None,
                             ctypes.byref(self._overlapped), None):
            raise ctypes.WinError(ctypes.get_last_error())
        self._waiting = True

    def read(self):
        """Returns ([(action, path below the folder)], lost). Raises OSError if the folder can no longer be watched."""
        found, lost = {}, False  # a dict keeps the order and drops repeats
        for _ in range(16):  # not forever, if changes come faster than they are read
            size = wintypes.DWORD()
            if _get_result(self._handle, ctypes.byref(self._overlapped), ctypes.byref(size), False):
                if size.value:
                    found.update(dict.fromkeys(_parse(ctypes.string_at(self._buffer, size.value))))
                else:
                    lost = True
            else:
                error = ctypes.get_last_error()
                if error == _INCOMPLETE:
                    break
                # aborted: the thread that made the request has ended
                if error not in (_TOO_MANY, _ABORTED):
                    self._waiting = False
                    raise ctypes.WinError(error)
                lost = True
            self._waiting = False
            self._request()
        return list(found), lost

    def close(self):
        if self._handle is None:
            return
        if self._waiting:  # Windows must be done with the buffer before it is freed
            _cancel(self._handle, ctypes.byref(self._overlapped))
            _get_result(self._handle, ctypes.byref(self._overlapped), ctypes.byref(wintypes.DWORD()), True)
            self._waiting = False
        _close_handle(self._handle)
        self._handle = None


def _parse(data):
    """The FILE_NOTIFY_INFORMATION entries in data."""
    start = 0
    while True:
        following, action, length = struct.unpack_from("<III", data, start)
        name = data[start + 12:start + 12 + length].decode("utf-16-le", "surrogatepass")
        yield (APPEARED if action in (1, 5) else OTHER), name
        if not following:
            return
        start += following
