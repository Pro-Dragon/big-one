import ctypes
import logging
import os
from ctypes import wintypes
from pathlib import Path

from service.config import (
    BOOTSTRAP_BATCH_SIZE,
    ROOT_PATH,
)
from service.state_store import StateStore


logger = logging.getLogger("BigOneService")

# -------------------------------------------------------
# Windows API setup for GetFileInformationByHandle.
#
# This is how we obtain the real NTFS file ID for
# each discovered file/directory during the initial
# full scan.
# -------------------------------------------------------

kernel32 = ctypes.WinDLL(
    "kernel32",
    use_last_error=True,
)

kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]

kernel32.CreateFileW.restype = wintypes.HANDLE


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    # Pack to 4 bytes to prevent ctypes from adding
    # 4 bytes of padding after FileAttributes to
    # align the c_uint64 fields. This caused
    # garbage File IDs!
    _pack_ = 4
    _fields_ = [
        ("FileAttributes", wintypes.DWORD),
        ("CreationTime", ctypes.c_uint64),
        ("LastAccessTime", ctypes.c_uint64),
        ("LastWriteTime", ctypes.c_uint64),
        ("VolumeSerialNumber", wintypes.DWORD),
        ("FileSizeHigh", wintypes.DWORD),
        ("FileSizeLow", wintypes.DWORD),
        ("NumberOfLinks", wintypes.DWORD),
        ("FileIndexHigh", wintypes.DWORD),
        ("FileIndexLow", wintypes.DWORD),
    ]


GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3

FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

INVALID_HANDLE = wintypes.HANDLE(-1).value


def _get_file_id(path: str) -> int | None:
    """Open a file/directory and return its NTFS file ID.

    Returns None if the file cannot be opened.
    """
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ,
        (
            FILE_SHARE_READ
            | FILE_SHARE_WRITE
            | FILE_SHARE_DELETE
        ),
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )

    if handle == INVALID_HANDLE:
        return None

    try:
        info = BY_HANDLE_FILE_INFORMATION()

        success = (
            kernel32.GetFileInformationByHandle(
                handle,
                ctypes.byref(info),
            )
        )

        if not success:
            return None

        file_id = (
            (
                ctypes.c_uint64(
                    info.FileIndexHigh
                ).value
                << 32
            )
            | ctypes.c_uint64(
                info.FileIndexLow
            ).value
        )

        return file_id

    finally:
        kernel32.CloseHandle(handle)


def _get_parent_id(path: str) -> int | None:
    """Get the NTFS file ID of the parent directory."""
    parent = str(Path(path).parent)

    if parent == path:
        return None

    return _get_file_id(parent)


def build_initial_state(
    state_store: StateStore,
):
    """Walk C:\\Users and populate file_state with
    real NTFS file IDs.

    Uses batch commits for performance.
    """
    logger.info(
        "Starting initial state build from %s",
        ROOT_PATH,
    )

    batch: list[tuple] = []
    total = 0
    skipped = 0

    for root, dirs, files in os.walk(ROOT_PATH):

        # Skip hidden directories, AppData, and system junctions
        # to dramatically speed up the initial scan.
        dirs[:] = [
            d for d in dirs
            if not d.startswith(".")
            and d.lower() not in (
                "appdata",
                "application data",
                "local settings",
            )
        ]

        root_path = Path(root)

        # Process directories.
        for directory in dirs:

            path = root_path / directory
            path_str = str(path)

            file_id = _get_file_id(path_str)

            if file_id is None:
                skipped += 1
                continue

            parent_id = _get_file_id(
                str(root_path)
            )

            batch.append((
                file_id,
                parent_id,
                directory,
                path_str,
                True,
                0,
            ))

        # Process files.
        for filename in files:

            path = root_path / filename
            path_str = str(path)

            file_id = _get_file_id(path_str)

            if file_id is None:
                skipped += 1
                continue

            parent_id = _get_file_id(
                str(root_path)
            )

            batch.append((
                file_id,
                parent_id,
                filename,
                path_str,
                False,
                0,
            ))

        # Flush batch when large enough.
        if len(batch) >= BOOTSTRAP_BATCH_SIZE:
            state_store.upsert_file_batch(batch)
            total += len(batch)
            batch.clear()

            if total % 5000 == 0:
                logger.info(
                    "Bootstrap progress: "
                    "%d entries indexed",
                    total,
                )

    # Flush remaining entries.
    if batch:
        state_store.upsert_file_batch(batch)
        total += len(batch)

    logger.info(
        "Initial state build complete. "
        "Indexed: %d, Skipped: %d",
        total,
        skipped,
    )