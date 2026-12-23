"""Host filesystem primitives with one ``os``-compatible surface.

Callers need descriptor-relative, no-follow, atomic and durable operations.
POSIX provides them through :mod:`os`; Windows provides them through the native
handle-relative API (:mod:`yantra.hostfs._windows`). Names, signatures and
``OSError`` behaviour follow :mod:`os`, so callers carry no platform branches.

``st_mode`` group/other bits mean "accessible to principals other than the
owner" on both hosts; on Windows they are derived from the object's DACL.
"""

from __future__ import annotations

import sys

if sys.platform == "win32":
    from yantra.hostfs import _windows as _backend
else:
    from yantra.hostfs import _posix as _backend

O_BINARY = _backend.O_BINARY
O_CLOEXEC = _backend.O_CLOEXEC
O_DIRECTORY = _backend.O_DIRECTORY
O_NOFOLLOW = _backend.O_NOFOLLOW
O_NONBLOCK = _backend.O_NONBLOCK

allocated_bytes = _backend.allocated_bytes
fstat = _backend.fstat
fsync = _backend.fsync
link = _backend.link
lstat = _backend.lstat
make_private = _backend.make_private
mkdir = _backend.mkdir
open = _backend.open
owned_by_current_user = _backend.owned_by_current_user
rename = _backend.rename
replace = _backend.replace
scandir = _backend.scandir
stat = _backend.stat
supports_dir_fd = _backend.supports_dir_fd
supports_descriptor_scan = _backend.supports_descriptor_scan
unlink = _backend.unlink
