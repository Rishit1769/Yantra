"""Owner-scoped OS single-instance lock for a local YANTRA runtime service."""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import cast

from yantra import hostfs
from yantra.core.errors import YantraError


class InstanceLockError(YantraError):
    """The instance lock could not be created or used."""

    code = "instance_lock_error"


class InstanceAlreadyRunningError(InstanceLockError):
    """Another runtime instance already holds the owner-scoped lock."""

    code = "instance_already_running"


class InstanceLock:
    """Exclusive, non-blocking OS lock over one lock file.

    The lock must be acquired before the runtime opens its writer or starts a
    service listener. POSIX uses ``fcntl.flock(LOCK_EX | LOCK_NB)``; Windows
    uses ``msvcrt.locking(LK_NBLCK)`` over one byte. The lock file is created
    with owner-only permissions. The OS releases the lock if the process exits
    unexpectedly; :meth:`release` releases it deterministically.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        """Return whether this handle currently owns the lock."""
        return self._fd is not None

    @property
    def acquired(self) -> bool:
        """Alias for :attr:`held`."""
        return self._fd is not None

    def acquire(self) -> None:
        """Acquire the lock non-blockingly or raise ``InstanceAlreadyRunningError``."""
        if self._fd is not None:
            raise InstanceLockError("instance lock is already held by this handle")
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | hostfs.O_NOFOLLOW
        try:
            fd = hostfs.open(self.path, flags, 0o600)
        except OSError as exc:
            raise InstanceLockError(f"cannot open instance lock file: {exc.strerror}") from exc
        try:
            if sys.platform == "win32":
                self._acquire_windows(fd)
            else:
                self._acquire_posix(fd)
                os.fchmod(fd, 0o600)
            self._fd = fd
        except BaseException:
            os.close(fd)
            raise

    def _acquire_posix(self, fd: int) -> None:
        assert sys.platform != "win32"
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise InstanceAlreadyRunningError(
                "another runtime instance already holds this owner lock"
            ) from exc

    def _msvcrt_locking(self) -> Callable[[int, int, int], None]:
        module = importlib.import_module("msvcrt")
        return cast(Callable[[int, int, int], None], module.locking)

    def _msvcrt_mode(self, name: str) -> int:
        module = importlib.import_module("msvcrt")
        return int(getattr(module, name))

    def _acquire_windows(self, fd: int) -> None:
        if hostfs.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            self._msvcrt_locking()(fd, self._msvcrt_mode("LK_NBLCK"), 1)
        except OSError as exc:
            raise InstanceAlreadyRunningError(
                "another runtime instance already holds this owner lock"
            ) from exc

    def release(self) -> None:
        """Release the lock and close its descriptor; safe to call repeatedly."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            if sys.platform == "win32":
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    self._msvcrt_locking()(fd, self._msvcrt_mode("LK_UNLCK"), 1)
                except OSError:
                    pass
            else:
                assert sys.platform != "win32"
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)

    def close(self) -> None:
        """Alias for :meth:`release`."""
        self.release()

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()
