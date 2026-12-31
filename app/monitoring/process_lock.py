from __future__ import annotations

import os
from pathlib import Path
import threading

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover
    import fcntl


class ProcessLockError(RuntimeError):
    """Raised when another Big-one process already owns the database lock."""

    def __init__(self, db_path: str | Path, lock_path: str | Path):
        self.db_path = str(db_path)
        self.lock_path = str(lock_path)
        super().__init__(
            f"Another Big-one process already holds the ownership lock for '{self.db_path}' "
            f"({self.lock_path})."
        )


def canonical_db_lock_path(db_path: str | Path) -> Path:
    """Resolve ``db_path`` canonically so equivalent paths share one OS lock."""
    raw = Path(os.path.normpath(os.path.abspath(str(db_path))))
    try:
        resolved = raw.resolve(strict=False)
    except OSError:
        resolved = raw
    canonical = os.path.normcase(os.path.normpath(str(resolved)))
    return Path(f"{canonical}.monitor.lock")


class ProcessOwnershipLock:
    """OS-managed non-blocking exclusive byte-range lock bound to a DB path.

    On Windows this uses ``msvcrt.locking(..., msvcrt.LK_NBLCK, 1)`` on an
    inheritably closed descriptor (``os.O_NOINHERIT``) so the operating system
    releases the lock immediately when the owning process exits or crashes.
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.lock_path = canonical_db_lock_path(self.db_path)
        self._fd: int | None = None
        self._guard = threading.Lock()

    @property
    def is_acquired(self) -> bool:
        with self._guard:
            return self._fd is not None

    def acquire(self) -> None:
        with self._guard:
            if self._fd is not None:
                return
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOINHERIT"):
                flags |= os.O_NOINHERIT
            fd = os.open(str(self.lock_path), flags, 0o600)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise ProcessLockError(self.db_path, self.lock_path) from exc
            self._fd = fd

    def release(self) -> None:
        with self._guard:
            fd = self._fd
            self._fd = None
        if fd is None:
            return
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> ProcessOwnershipLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass


def is_process_lock_held(db_path: str | Path) -> bool:
    """Return True if another live handle/process currently owns the DB lock."""
    lock = ProcessOwnershipLock(db_path)
    if not lock.lock_path.exists():
        return False
    try:
        lock.acquire()
    except ProcessLockError:
        return True
    else:
        lock.release()
        return False

