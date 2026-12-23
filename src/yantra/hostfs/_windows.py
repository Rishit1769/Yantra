"""Windows backend built on handle-relative native file operations.

Relative operations take a single name and resolve it against an open directory
handle with ``NtCreateFile``; reparse points (symlinks, junctions and any other
redirecting entry) are never followed. Renames and deletes use POSIX semantics,
so a name changes atomically even while handles are open. Objects created with
an owner-only mode receive a protected DACL for the current user, SYSTEM and
Administrators.

Requires NTFS (or another filesystem with file IDs, hard links and POSIX
rename). Operations the filesystem cannot provide raise ``OSError``.
"""

from __future__ import annotations

import sys

assert sys.platform == "win32"  # narrows the type checker

import ctypes
import errno
import functools
import msvcrt
import os
import stat as stat_module
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

# Flags absent from the Windows CRT. The values do not overlap ``os.O_*``.
O_DIRECTORY = 0x01000000
O_NOFOLLOW = 0x02000000
O_NONBLOCK = 0x04000000
O_BINARY: int = os.O_BINARY
O_CLOEXEC: int = os.O_NOINHERIT

_DELETE = 0x00010000
_READ_CONTROL = 0x00020000
_SYNCHRONIZE = 0x00100000
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_WRITE_ATTRIBUTES = 0x0100
_FILE_GENERIC_READ = 0x00120089
_FILE_GENERIC_WRITE = 0x00120116
_FILE_TRAVERSE = 0x0020

_SHARE_ALL = 0x1 | 0x2 | 0x4
_ATTR_DIRECTORY = 0x0010
_ATTR_NORMAL = 0x0080
_ATTR_SPARSE = 0x0200
_ATTR_REPARSE = 0x0400
_ATTR_COMPRESSED = 0x0800

_FILE_OPEN = 1
_FILE_CREATE = 2
_FILE_OPEN_IF = 3
_FILE_OVERWRITE = 4
_FILE_OVERWRITE_IF = 5

_DIRECTORY_FILE = 0x00000001
_SYNCHRONOUS = 0x00000020
_NON_DIRECTORY_FILE = 0x00000040
_OPEN_REPARSE_POINT = 0x00200000

_BACKUP_SEMANTICS = 0x02000000
_CREATE_REPARSE_FLAG = 0x00200000
_OBJ_CASE_INSENSITIVE = 0x40

_INFO_LINK = 11
_INFO_DISPOSITION_EX = 64
_INFO_RENAME_EX = 65

_ERRNO_BY_STATUS = {
    0xC0000022: errno.EACCES,  # access denied
    0xC0000034: errno.ENOENT,  # name not found
    0xC000003A: errno.ENOENT,  # path not found
    0xC0000056: errno.ENOENT,  # delete pending
    0xC0000035: errno.EEXIST,  # name collision
    0xC0000043: errno.EACCES,  # sharing violation
    0xC000007F: errno.ENOSPC,  # disk full
    0xC00000BA: errno.EISDIR,
    0xC0000101: errno.ENOTEMPTY,
    0xC0000103: errno.ENOTDIR,
    0xC00000D4: errno.EXDEV,
    0xC0000121: errno.EACCES,  # cannot delete
}

_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{index}" for index in range(10)]
    + [f"LPT{index}" for index in range(10)]
)

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.ULONG),
        ("RootDirectory", wintypes.HANDLE),
        ("ObjectName", ctypes.POINTER(_UnicodeString)),
        ("Attributes", wintypes.ULONG),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class _StandardInfo(ctypes.Structure):
    _fields_ = [
        ("AllocationSize", ctypes.c_longlong),
        ("EndOfFile", ctypes.c_longlong),
        ("NumberOfLinks", wintypes.DWORD),
        ("DeletePending", wintypes.BOOLEAN),
        ("Directory", wintypes.BOOLEAN),
    ]


class _AttributeTagInfo(ctypes.Structure):
    _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]


class _AclSizeInfo(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


def _api(library: ctypes.WinDLL, name: str, result: Any, *arguments: Any) -> Any:
    function = getattr(library, name)
    function.restype = result
    function.argtypes = list(arguments)
    return function


_PVOID = ctypes.c_void_p
_POINTER_PVOID = ctypes.POINTER(ctypes.c_void_p)

_NtCreateFile = _api(
    _ntdll,
    "NtCreateFile",
    wintypes.LONG,
    ctypes.POINTER(wintypes.HANDLE),
    wintypes.DWORD,
    ctypes.POINTER(_ObjectAttributes),
    ctypes.POINTER(_IoStatusBlock),
    _PVOID,
    wintypes.ULONG,
    wintypes.ULONG,
    wintypes.ULONG,
    wintypes.ULONG,
    _PVOID,
    wintypes.ULONG,
)
_NtSetInformationFile = _api(
    _ntdll,
    "NtSetInformationFile",
    wintypes.LONG,
    wintypes.HANDLE,
    ctypes.POINTER(_IoStatusBlock),
    _PVOID,
    wintypes.ULONG,
    ctypes.c_int,
)
_RtlNtStatusToDosError = _api(_ntdll, "RtlNtStatusToDosError", wintypes.ULONG, wintypes.LONG)
_CreateFileW = _api(
    _kernel32,
    "CreateFileW",
    wintypes.HANDLE,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    _PVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
)
_CloseHandle = _api(_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_ReOpenFile = _api(
    _kernel32,
    "ReOpenFile",
    wintypes.HANDLE,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
)
_FlushFileBuffers = _api(_kernel32, "FlushFileBuffers", wintypes.BOOL, wintypes.HANDLE)
_GetInfo = _api(
    _kernel32,
    "GetFileInformationByHandleEx",
    wintypes.BOOL,
    wintypes.HANDLE,
    ctypes.c_int,
    _PVOID,
    wintypes.DWORD,
)
_LocalFree = _api(_kernel32, "LocalFree", _PVOID, _PVOID)
_GetCurrentProcess = _api(_kernel32, "GetCurrentProcess", wintypes.HANDLE)
_OpenProcessToken = _api(
    _advapi32,
    "OpenProcessToken",
    wintypes.BOOL,
    wintypes.HANDLE,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.HANDLE),
)
_GetTokenInformation = _api(
    _advapi32,
    "GetTokenInformation",
    wintypes.BOOL,
    wintypes.HANDLE,
    ctypes.c_int,
    _PVOID,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
)
_SidToString = _api(_advapi32, "ConvertSidToStringSidW", wintypes.BOOL, _PVOID, _POINTER_PVOID)
_SddlToDescriptor = _api(
    _advapi32,
    "ConvertStringSecurityDescriptorToSecurityDescriptorW",
    wintypes.BOOL,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    _POINTER_PVOID,
    ctypes.POINTER(wintypes.ULONG),
)
_GetSecurityInfo = _api(
    _advapi32,
    "GetSecurityInfo",
    wintypes.DWORD,
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.DWORD,
    _POINTER_PVOID,
    _POINTER_PVOID,
    _POINTER_PVOID,
    _POINTER_PVOID,
    _POINTER_PVOID,
)
_GetDacl = _api(
    _advapi32,
    "GetSecurityDescriptorDacl",
    wintypes.BOOL,
    _PVOID,
    ctypes.POINTER(wintypes.BOOL),
    _POINTER_PVOID,
    ctypes.POINTER(wintypes.BOOL),
)
_SetNamedSecurityInfo = _api(
    _advapi32,
    "SetNamedSecurityInfoW",
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.c_int,
    wintypes.DWORD,
    _PVOID,
    _PVOID,
    _PVOID,
    _PVOID,
)
_GetAclInformation = _api(
    _advapi32, "GetAclInformation", wintypes.BOOL, _PVOID, _PVOID, wintypes.DWORD, ctypes.c_int
)
_GetAce = _api(_advapi32, "GetAce", wintypes.BOOL, _PVOID, wintypes.DWORD, _POINTER_PVOID)

_INVALID_HANDLE = wintypes.HANDLE(-1).value


def _last_error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


def _status_error(status: int, name: str) -> OSError:
    code = _ERRNO_BY_STATUS.get(status & 0xFFFFFFFF)
    if code is not None:
        return OSError(code, os.strerror(code), name)
    return ctypes.WinError(_RtlNtStatusToDosError(status))


def _sid_string(sid: int) -> str:
    text = ctypes.c_void_p()
    if not _SidToString(sid, ctypes.byref(text)) or text.value is None:
        raise _last_error()
    try:
        return ctypes.wstring_at(text.value)
    finally:
        _LocalFree(text)


@functools.cache
def _user_sid() -> str:
    token = wintypes.HANDLE()
    if not _OpenProcessToken(_GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise _last_error()
    try:
        needed = wintypes.DWORD()
        _GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        if not _GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
            raise _last_error()
        sid = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_USER.User.Sid
        assert sid is not None
        return _sid_string(sid)
    finally:
        _CloseHandle(token)


@functools.cache
def _private_descriptor(directory: bool) -> int:
    """Return a process-lifetime security descriptor granting only the owner set."""
    inherit = "OICI" if directory else ""
    aces = "".join(f"(A;{inherit};FA;;;{sid})" for sid in (_user_sid(), "SY", "BA"))
    descriptor = ctypes.c_void_p()
    if not _SddlToDescriptor(f"D:P{aces}", 1, ctypes.byref(descriptor), None):
        raise _last_error()
    assert descriptor.value is not None
    return descriptor.value


def _shared_bits(handle: int) -> int:
    """Return POSIX-style group/other bits from the object's DACL."""
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = _GetSecurityInfo(
        handle, 1, 0x4, None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor)
    )
    if error:
        raise ctypes.WinError(error)
    try:
        if dacl.value is None:
            return 0o077  # A null DACL grants everyone everything.
        size = _AclSizeInfo()
        if not _GetAclInformation(dacl, ctypes.byref(size), ctypes.sizeof(size), 2):
            raise _last_error()
        trusted = {_user_sid(), "S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4"}
        bits = 0
        for index in range(size.AceCount):
            ace = ctypes.c_void_p()
            if not _GetAce(dacl, index, ctypes.byref(ace)) or ace.value is None:
                raise _last_error()
            kind = ctypes.c_ubyte.from_address(ace.value).value
            flags = ctypes.c_ubyte.from_address(ace.value + 1).value
            # Only allow ACEs that apply to this object; denies are ignored (conservative).
            if kind != 0 or flags & 0x08:
                continue
            if _sid_string(ace.value + 8) in trusted:
                continue
            mask = wintypes.DWORD.from_address(ace.value + 4).value
            if mask & 0x500D0156:  # any write, delete or re-permission right
                bits |= 0o022
            if mask & 0x90000001:
                bits |= 0o044
            if mask & 0x30000020:
                bits |= 0o011
        return bits
    finally:
        _LocalFree(descriptor)


def _is_reparse(handle: int) -> bool:
    info = _AttributeTagInfo()
    if not _GetInfo(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise _last_error()
    return bool(info.FileAttributes & _ATTR_REPARSE)


def _require_name(name: str) -> str:
    """Accept exactly one literal name that cannot redirect or alias."""
    if (
        name in ("", ".", "..")
        or any(character in name for character in '\\/:*?"<>|\0')
        or name.endswith((".", " "))
        or name.split(".")[0].upper() in _RESERVED_NAMES
    ):
        raise OSError(errno.EINVAL, "unsupported relative name", name)
    return name


def _nt_open(
    name: str,
    dir_fd: int,
    *,
    access: int,
    disposition: int,
    options: int,
    descriptor: int | None = None,
) -> int:
    buffer = ctypes.create_unicode_buffer(_require_name(name))
    length = len(name.encode("utf-16-le"))
    unicode_name = _UnicodeString(length, length, ctypes.addressof(buffer))
    attributes = _ObjectAttributes(
        ctypes.sizeof(_ObjectAttributes),
        msvcrt.get_osfhandle(dir_fd),
        ctypes.pointer(unicode_name),
        _OBJ_CASE_INSENSITIVE,
        descriptor,
        None,
    )
    handle = wintypes.HANDLE()
    status = _NtCreateFile(
        ctypes.byref(handle),
        access | _SYNCHRONIZE | _FILE_READ_ATTRIBUTES,
        ctypes.byref(attributes),
        ctypes.byref(_IoStatusBlock()),
        None,
        _ATTR_NORMAL,
        _SHARE_ALL,
        disposition,
        options | _SYNCHRONOUS | _OPEN_REPARSE_POINT,
        None,
        0,
    )
    if status < 0:
        raise _status_error(status, name)
    assert handle.value is not None
    return handle.value


def _long_path(path: str) -> str:
    if len(path) < 248 or path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\" + os.path.abspath(path)


def _path_handle(path: str, access: int, *, follow: bool = False) -> int:
    flags = _BACKUP_SEMANTICS | (0 if follow else _CREATE_REPARSE_FLAG)
    handle = _CreateFileW(_long_path(path), access, _SHARE_ALL, None, 3, flags, None)
    if handle == _INVALID_HANDLE:
        raise _last_error()
    return handle


def _descriptor_for(handle: int, access_flags: int) -> int:
    try:
        descriptor = msvcrt.open_osfhandle(handle, access_flags | os.O_NOINHERIT)
    except OSError:
        _CloseHandle(handle)
        raise
    msvcrt.setmode(descriptor, os.O_BINARY)
    return descriptor


def open(
    path: str | os.PathLike[str],
    flags: int,
    mode: int = 0o777,
    *,
    dir_fd: int | None = None,
) -> int:
    name = os.fsdecode(path)
    writing = bool(flags & (os.O_WRONLY | os.O_RDWR))
    directory = bool(flags & O_DIRECTORY)
    if directory:
        # Flushing a directory requires write access to it.
        candidates = [_FILE_GENERIC_READ | _FILE_GENERIC_WRITE | _FILE_TRAVERSE]
        candidates.append(_FILE_GENERIC_READ | _FILE_TRAVERSE)
    elif flags & os.O_RDWR:
        candidates = [_FILE_GENERIC_READ | _FILE_GENERIC_WRITE]
    elif writing:
        candidates = [_FILE_GENERIC_WRITE]
    else:
        candidates = [_FILE_GENERIC_READ]

    if flags & os.O_CREAT:
        if flags & os.O_EXCL:
            disposition = _FILE_CREATE
        else:
            disposition = _FILE_OVERWRITE_IF if flags & os.O_TRUNC else _FILE_OPEN_IF
    else:
        disposition = _FILE_OVERWRITE if flags & os.O_TRUNC else _FILE_OPEN

    for position, access in enumerate(candidates):
        try:
            if dir_fd is None:
                if disposition != _FILE_OPEN:
                    return _open_path_for_write(name, flags, mode, access, disposition)
                handle = _path_handle(name, access, follow=not flags & O_NOFOLLOW)
            else:
                handle = _nt_open(
                    name,
                    dir_fd,
                    access=access | _READ_CONTROL,
                    disposition=disposition,
                    options=_DIRECTORY_FILE if directory else _NON_DIRECTORY_FILE,
                    descriptor=_creation_descriptor(flags, mode, directory=directory),
                )
            break
        except PermissionError:
            if position == len(candidates) - 1:
                raise
    else:  # pragma: no cover - the loop always breaks or raises
        raise AssertionError("unreachable")

    try:
        if _is_reparse(handle):
            raise OSError(errno.ELOOP, "refusing to follow a reparse point", name)
        if directory:
            info = _StandardInfo()
            if not _GetInfo(handle, 1, ctypes.byref(info), ctypes.sizeof(info)):
                raise _last_error()
            if not info.Directory:
                raise OSError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), name)
    except BaseException:
        _CloseHandle(handle)
        raise
    return _descriptor_for(handle, flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND))


def _creation_descriptor(flags: int, mode: int, *, directory: bool) -> int | None:
    if not flags & os.O_CREAT or mode & 0o077:
        return None
    return _private_descriptor(directory)


def _open_path_for_write(name: str, flags: int, mode: int, access: int, disposition: int) -> int:
    """Create or truncate by path, through a pinned handle on the parent."""
    parent, leaf = os.path.split(os.path.abspath(name))
    parent_fd = open(parent, os.O_RDONLY | O_DIRECTORY)
    try:
        handle = _nt_open(
            leaf,
            parent_fd,
            access=access | _READ_CONTROL,
            disposition=disposition,
            options=_NON_DIRECTORY_FILE,
            descriptor=_creation_descriptor(flags, mode, directory=False),
        )
    finally:
        os.close(parent_fd)
    if _is_reparse(handle):
        _CloseHandle(handle)
        raise OSError(errno.ELOOP, "refusing to follow a reparse point", name)
    return _descriptor_for(handle, flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND))


def _with_mode(observed: os.stat_result, mode: int) -> os.stat_result:
    fields = list(observed[:10])
    fields[0] = mode
    extra = {
        name: getattr(observed, name)
        for name in (
            "st_atime",
            "st_mtime",
            "st_ctime",
            "st_atime_ns",
            "st_mtime_ns",
            "st_ctime_ns",
        )
    }
    return os.stat_result(fields, extra)


def _handle_stat(descriptor: int) -> os.stat_result:
    observed = os.fstat(descriptor)
    handle = msvcrt.get_osfhandle(descriptor)
    if _is_reparse(handle):
        return _with_mode(observed, stat_module.S_IFLNK | 0o777)
    owner = 0o700 if stat_module.S_ISDIR(observed.st_mode) else 0o600
    kind = stat_module.S_IFMT(observed.st_mode)
    return _with_mode(observed, kind | owner | _shared_bits(handle))


def fstat(descriptor: int) -> os.stat_result:
    observed = os.fstat(descriptor)
    if not (stat_module.S_ISREG(observed.st_mode) or stat_module.S_ISDIR(observed.st_mode)):
        return observed
    return _handle_stat(descriptor)


def stat(
    path: str | os.PathLike[str],
    *,
    dir_fd: int | None = None,
    follow_symlinks: bool = True,
) -> os.stat_result:
    name = os.fsdecode(path)
    access = _READ_CONTROL | _FILE_READ_ATTRIBUTES
    if dir_fd is None:
        handle = _path_handle(name, access, follow=follow_symlinks)
    else:
        handle = _nt_open(name, dir_fd, access=access, disposition=_FILE_OPEN, options=0)
    descriptor = _descriptor_for(handle, os.O_RDONLY)
    try:
        return _handle_stat(descriptor)
    finally:
        os.close(descriptor)


def lstat(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> os.stat_result:
    return stat(path, dir_fd=dir_fd, follow_symlinks=False)


def mkdir(path: str | os.PathLike[str], mode: int = 0o777, *, dir_fd: int | None = None) -> None:
    name = os.fsdecode(path)
    if dir_fd is None:
        parent, leaf = os.path.split(os.path.abspath(name))
        parent_fd = open(parent, os.O_RDONLY | O_DIRECTORY)
        try:
            mkdir(leaf, mode, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        return
    handle = _nt_open(
        name,
        dir_fd,
        access=_FILE_GENERIC_READ,
        disposition=_FILE_CREATE,
        options=_DIRECTORY_FILE,
        descriptor=None if mode & 0o077 else _private_descriptor(True),
    )
    _CloseHandle(handle)


def _entry_handle(path: str | os.PathLike[str], dir_fd: int | None, access: int) -> int:
    name = os.fsdecode(path)
    if dir_fd is None:
        return _path_handle(name, access | _SYNCHRONIZE)
    return _nt_open(name, dir_fd, access=access, disposition=_FILE_OPEN, options=0)


def _set_information(handle: int, information: Any, kind: int, name: str) -> None:
    status = _NtSetInformationFile(
        handle,
        ctypes.byref(_IoStatusBlock()),
        ctypes.byref(information),
        ctypes.sizeof(information),
        kind,
    )
    if status < 0:
        raise _status_error(status, name)


def unlink(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> None:
    handle = _entry_handle(path, dir_fd, _DELETE)
    try:
        info = _StandardInfo()
        if not _GetInfo(handle, 1, ctypes.byref(info), ctypes.sizeof(info)):
            raise _last_error()
        if info.Directory and not _is_reparse(handle):
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM), os.fsdecode(path))
        # DELETE | POSIX_SEMANTICS | IGNORE_READONLY_ATTRIBUTE
        _set_information(handle, wintypes.ULONG(0x13), _INFO_DISPOSITION_EX, os.fsdecode(path))
    finally:
        _CloseHandle(handle)


def _place(
    source: str | os.PathLike[str],
    target: str | os.PathLike[str],
    *,
    src_dir_fd: int | None,
    dst_dir_fd: int | None,
    kind: int,
    flags: int,
) -> None:
    """Rename or hard-link ``source`` to ``target`` relative to a pinned directory."""
    target_name = os.fsdecode(target)
    owned: int | None = None
    if dst_dir_fd is None:
        parent, target_name = os.path.split(os.path.abspath(target_name))
        owned = dst_dir_fd = open(parent, os.O_RDONLY | O_DIRECTORY)
    try:
        _require_name(target_name)
        characters = len(target_name.encode("utf-16-le")) // 2

        class _Placement(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.ULONG),
                ("RootDirectory", wintypes.HANDLE),
                ("FileNameLength", wintypes.ULONG),
                ("FileName", ctypes.c_wchar * (characters + 1)),
            ]

        placement = _Placement(flags, msvcrt.get_osfhandle(dst_dir_fd), characters * 2, target_name)
        handle = _entry_handle(source, src_dir_fd, _DELETE | _FILE_WRITE_ATTRIBUTES)
        try:
            _set_information(handle, placement, kind, target_name)
        finally:
            _CloseHandle(handle)
    finally:
        if owned is not None:
            os.close(owned)


def link(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    src_dir_fd: int | None = None,
    dst_dir_fd: int | None = None,
) -> None:
    """Create-only hard link."""
    _place(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, kind=_INFO_LINK, flags=0)


def replace(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    src_dir_fd: int | None = None,
    dst_dir_fd: int | None = None,
) -> None:
    """Atomically rename, replacing an existing file."""
    # REPLACE_IF_EXISTS | POSIX_SEMANTICS
    _place(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, kind=_INFO_RENAME_EX, flags=3)


rename = replace


class _Entry:
    """The part of :class:`os.DirEntry` that descriptor scans use."""

    def __init__(self, name: str, attributes: int) -> None:
        self.name = name
        self._attributes = attributes

    def is_symlink(self) -> bool:
        return bool(self._attributes & _ATTR_REPARSE)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return not self.is_symlink() and bool(self._attributes & _ATTR_DIRECTORY)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return not self.is_symlink() and not self._attributes & _ATTR_DIRECTORY


class _Scan:
    """Streaming enumeration of an open directory handle."""

    def __init__(self, descriptor: int) -> None:
        self._entries = _enumerate(msvcrt.get_osfhandle(descriptor))

    def __iter__(self) -> _Scan:
        return self

    def __next__(self) -> _Entry:
        return next(self._entries)

    def __enter__(self) -> _Scan:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._entries.close()


def _enumerate(handle: int) -> Any:
    buffer = ctypes.create_string_buffer(64 * 1024)
    kind = 11  # FileIdBothDirectoryRestartInfo
    while True:
        if not _GetInfo(handle, kind, buffer, len(buffer)):
            if ctypes.get_last_error() == 18:  # ERROR_NO_MORE_FILES
                return
            raise _last_error()
        kind = 10  # FileIdBothDirectoryInfo
        offset = 0
        while True:
            base = ctypes.addressof(buffer) + offset
            step = wintypes.ULONG.from_address(base).value
            attributes = wintypes.ULONG.from_address(base + 56).value
            length = wintypes.ULONG.from_address(base + 60).value
            name = ctypes.wstring_at(base + 104, length // 2)
            if name not in (".", ".."):
                yield _Entry(name, attributes)
            if not step:
                break
            offset += step


def scandir(descriptor: int) -> _Scan:
    return _Scan(descriptor)


def fsync(descriptor: int) -> None:
    """Flush to stable storage, including descriptors opened read-only."""
    handle = msvcrt.get_osfhandle(descriptor)
    if _FlushFileBuffers(handle):
        return
    if ctypes.get_last_error() != 5:  # ERROR_ACCESS_DENIED
        raise _last_error()
    writable = _ReOpenFile(handle, _GENERIC_WRITE, _SHARE_ALL, _BACKUP_SEMANTICS)
    if writable == _INVALID_HANDLE:
        raise _last_error()
    try:
        if not _FlushFileBuffers(writable):
            raise _last_error()
    finally:
        _CloseHandle(writable)


def supports_dir_fd(*functions: Callable[..., object]) -> bool:
    return True


def supports_descriptor_scan() -> bool:
    return True


def allocated_bytes(descriptor: int, observed: os.stat_result) -> int:
    """Return allocated bytes; sparse or compressed files are unproven (0)."""
    handle = msvcrt.get_osfhandle(descriptor)
    tag = _AttributeTagInfo()
    info = _StandardInfo()
    if not _GetInfo(handle, 9, ctypes.byref(tag), ctypes.sizeof(tag)):
        return 0
    if tag.FileAttributes & (_ATTR_SPARSE | _ATTR_COMPRESSED):
        return 0
    if not _GetInfo(handle, 1, ctypes.byref(info), ctypes.sizeof(info)):
        return 0
    return max(0, info.AllocationSize)


def owned_by_current_user(path: str | os.PathLike[str]) -> bool:
    """Whether the owner is this user, or Administrators or SYSTEM acting for it.

    Ownership matters beside the DACL because an owner can always rewrite it.
    """
    handle = _path_handle(os.fsdecode(path), _READ_CONTROL, follow=False)
    try:
        owner = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        error = _GetSecurityInfo(
            handle, 1, 0x1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor)
        )
        if error:
            raise ctypes.WinError(error)
        try:
            if owner.value is None:
                return False
            return _sid_string(owner.value) in {_user_sid(), "S-1-5-18", "S-1-5-32-544"}
        finally:
            _LocalFree(descriptor)
    finally:
        _CloseHandle(handle)


def make_private(path: str | os.PathLike[str], *, directory: bool) -> None:
    """Replace the DACL with a protected owner-only one."""
    present = wintypes.BOOL()
    defaulted = wintypes.BOOL()
    dacl = ctypes.c_void_p()
    if not _GetDacl(
        _private_descriptor(directory),
        ctypes.byref(present),
        ctypes.byref(dacl),
        ctypes.byref(defaulted),
    ):
        raise _last_error()
    # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
    error = _SetNamedSecurityInfo(os.fsdecode(path), 1, 0x80000004, None, None, dacl, None)
    if error:
        raise ctypes.WinError(error)
