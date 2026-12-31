from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import stat
import threading
from typing import Iterable

from app.config import (
    INDEX_ROOT_DIR,
    MONITOR_EXCLUDED_DIR_SUFFIXES,
    MONITOR_EXCLUDED_DIRS,
    SUPPORTED_EXTENSIONS,
)
from app.core.index_builder import normalize_file_id, normalize_volume_id

_CONN_LOCKS_GUARD = threading.Lock()
_CONN_LOCKS: dict[int, threading.RLock] = {}


def get_connection_lock(conn: sqlite3.Connection) -> threading.RLock:
    """Return a shared re-entrant lock bound to a specific ``sqlite3.Connection``."""
    key = id(conn)
    with _CONN_LOCKS_GUARD:
        lock = _CONN_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CONN_LOCKS[key] = lock
        return lock


def release_connection_lock(conn: sqlite3.Connection) -> None:
    """Drop the lock entry when an owned ``sqlite3.Connection`` is closed."""
    key = id(conn)
    with _CONN_LOCKS_GUARD:
        _CONN_LOCKS.pop(key, None)


_FILE_ATTRIBUTE_REPARSE_POINT = getattr(
    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400
)

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.FindFirstFileW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(wintypes.WIN32_FIND_DATAW),
    ]
    _kernel32.FindFirstFileW.restype = wintypes.HANDLE
    _kernel32.FindClose.argtypes = [wintypes.HANDLE]
    _kernel32.FindClose.restype = wintypes.BOOL
    _kernel32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    _kernel32.GetVolumeInformationW.restype = wintypes.BOOL
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
else:
    _kernel32 = None
    _INVALID_HANDLE_VALUE = -1


def stat_volume_id(path: str | Path) -> str | None:
    """Return normalized volume ID for ``path`` via ``os.lstat`` (with Win32 fallback)."""
    try:
        st = os.lstat(path)
    except OSError:
        return None

    raw_dev = getattr(st, "st_dev", 0) or 0
    if isinstance(raw_dev, int) and raw_dev > 0:
        return normalize_volume_id(raw_dev)

    if os.name == "nt" and _kernel32 is not None:
        anchor = os.path.splitdrive(os.path.abspath(str(path)))[0]
        if anchor:
            root_str = anchor if anchor.endswith("\\") else anchor + "\\"
            serial = wintypes.DWORD(0)
            ok = _kernel32.GetVolumeInformationW(
                root_str,
                None,
                0,
                ctypes.byref(serial),
                None,
                None,
                None,
                0,
            )
            if ok and serial.value > 0:
                return f"vol32:{int(serial.value):08x}"
    return None


_WINDOWS_DRIVE_DISCONNECTED_ERRORS = frozenset({2, 3, 20, 21, 55, 67, 1167, 1231})
_WINDOWS_TEMP_ACCESS_ERRORS = frozenset({5, 32, 33})


@dataclass(frozen=True)
class FolderValidationResult:
    """Result of validating the user-selected single parent monitoring folder."""

    valid: bool
    root_path: str | None = None
    resolved_path: Path | None = None
    relative_path: str | None = None
    reason: str | None = None
    volume_id: str | None = None


@dataclass(frozen=True)
class RootHealthResult:
    """Classification of a persisted root's availability and volume integrity."""

    status: str  # "healthy" | "temporarily_unavailable" | "recovery_required"
    reason: str | None = None
    resolved_path: Path | None = None
    volume_id: str | None = None


def normalize_drive_case(path_str: str) -> str:
    drive, tail = os.path.splitdrive(path_str)
    if len(drive) == 2 and drive[1] == ":":
        return drive.upper() + tail
    return path_str


def canonical_lexical_path(raw_path: str | Path) -> str:
    """Normalize any path lexically without touching the filesystem."""
    return normalize_drive_case(os.path.normpath(os.path.abspath(str(raw_path))))


def normalize_path_key(raw_path: str | Path) -> str:
    """Return case-normalized Windows comparison key without touching the filesystem."""
    return os.path.normcase(canonical_lexical_path(raw_path))


class PathValidator:
    """Validates and normalizes paths under a single selected parent folder.

    ``root_dir`` (defaulting to ``Path.home()``) serves only as the default
    parent folder and base for relative paths — NOT as a security boundary.
    Folders anywhere on local drives (including drive roots like ``C:\\``)
    are valid subjects of selection, while case-insensitive segment boundaries,
    relative ``..`` traversal blocks, internal exclusions, and reparse-point /
    junction / symlink blocks remain enforced.
    """

    def __init__(
        self,
        root_dir: str | Path | None = None,
        supported_extensions: Iterable[str] | None = None,
    ):
        base = Path(root_dir) if root_dir is not None else INDEX_ROOT_DIR
        self.root_dir = Path(self._normalize_drive_case(os.path.normpath(os.path.abspath(str(base)))))
        self._root_normcase = os.path.normcase(str(self.root_dir))
        self.supported_extensions = frozenset(
            ext.lower()
            for ext in (
                supported_extensions
                if supported_extensions is not None
                else SUPPORTED_EXTENSIONS
            )
        )
        # Built-in internal exclusions (not user-configurable).
        self._excluded_dirs = frozenset(MONITOR_EXCLUDED_DIRS)
        self._excluded_dir_suffixes = tuple(
            s.casefold() for s in MONITOR_EXCLUDED_DIR_SUFFIXES
        )

    @staticmethod
    def _normalize_drive_case(path_str: str) -> str:
        return normalize_drive_case(path_str)

    def path_key(self, raw_path: str | Path) -> str:
        """Centralized case-normalized key (works for deleted/non-existent paths)."""
        normalized = self.normalize_path(raw_path)
        if normalized is not None:
            return os.path.normcase(str(normalized))
        return normalize_path_key(raw_path)

    def canonical_path_str(self, raw_path: str | Path) -> str | None:
        """Centralized lexical absolute path string without disk resolution."""
        normalized = self.normalize_path(raw_path)
        return str(normalized) if normalized is not None else None

    @staticmethod
    def _is_drive_relative(raw_str: str) -> bool:
        """Return True for Windows drive-relative paths such as ``C:foo.txt``."""
        return (
            len(raw_str) >= 2
            and raw_str[0].isalpha()
            and raw_str[1] == ":"
            and (len(raw_str) == 2 or raw_str[2] not in ("\\", "/"))
        )

    def normalize_path(self, raw_path: str | Path) -> Path | None:
        """Normalize ``raw_path`` lexically without following symlinks or junctions.

        Rejects empty paths, NUL bytes, drive-relative paths, UNC network paths,
        and relative ``..`` traversals escaping ``self.root_dir``. Valid local
        absolute paths anywhere on disk (including ``C:\\``) are accepted.
        """
        if raw_path is None:
            return None

        raw_str = str(raw_path)
        if not raw_str or raw_str.strip() == "" or "\x00" in raw_str:
            return None
        if self._is_drive_relative(raw_str):
            return None

        # Reject UNC network paths unless default root_dir itself is UNC.
        if (raw_str.startswith("\\\\") or raw_str.startswith("//")) and not (
            str(self.root_dir).startswith("\\\\")
        ):
            return None

        if os.path.isabs(raw_str):
            norm_str = self._normalize_drive_case(os.path.normpath(raw_str))
            return Path(norm_str)

        candidate_str = self._normalize_drive_case(
            os.path.normpath(os.path.join(str(self.root_dir), raw_str))
        )
        candidate = Path(candidate_str)
        if not self.is_within_directory(candidate, self.root_dir):
            return None
        return candidate

    def is_within_directory(
        self,
        candidate: str | Path,
        directory: str | Path,
    ) -> bool:
        """Return True if ``candidate`` equals or is strictly inside ``directory``."""
        cand_norm = os.path.normcase(
            os.path.normpath(os.path.abspath(str(candidate)))
        )
        dir_norm = os.path.normcase(
            os.path.normpath(os.path.abspath(str(directory)))
        )
        try:
            Path(cand_norm).relative_to(Path(dir_norm))
            return True
        except ValueError:
            return False

    def to_relative(self, raw_path: str | Path) -> str | None:
        """Return path relative to ``self.root_dir`` when inside it, else ``None``."""
        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return None
        if not self.is_within_directory(normalized, self.root_dir):
            return None
        if os.path.normcase(str(normalized)) == self._root_normcase:
            return "."
        return os.path.relpath(str(normalized), str(self.root_dir))

    def canonicalize_existing_case(self, normalized_path: Path) -> Path:
        """Resolve exact on-disk casing across every segment without following links."""
        parts = normalized_path.parts
        if not parts:
            return normalized_path
        if _kernel32 is None or len(parts) <= 1:
            return Path(self._normalize_drive_case(str(normalized_path)))

        current = Path(self._normalize_drive_case(parts[0]))
        find_data = wintypes.WIN32_FIND_DATAW()
        for part in parts[1:]:
            candidate = current / part
            handle = _kernel32.FindFirstFileW(
                str(candidate), ctypes.byref(find_data)
            )
            if handle != _INVALID_HANDLE_VALUE:
                try:
                    true_name = find_data.cFileName or part
                finally:
                    _kernel32.FindClose(handle)
            else:
                true_name = part
            current = current / true_name
        return current

    def resolve_root_path(self, raw_path: str | Path) -> Path | None:
        """Resolve an absolute or ``root_dir``-relative folder specification."""
        if raw_path is None:
            return None
        raw_str = str(raw_path).strip()
        if raw_str == ".":
            return self.root_dir
        return self.normalize_path(raw_path)

    def is_reparse_point(self, path: str | Path) -> bool:
        """Return True if ``path`` itself is a symlink, junction, or reparse point."""
        try:
            st = os.lstat(path)
        except OSError:
            return False

        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)

    def inspect_chain(
        self,
        normalized_path: Path,
        *,
        check_leaf: bool = True,
    ) -> tuple[bool, str | None]:
        """Inspect all path segments from filesystem anchor down to ``normalized_path``.

        Returns ``(True, None)`` if safe, or ``(False, reason)`` if any segment
        is a reparse point, missing, or inaccessible.
        """
        parts = normalized_path.parts
        if not parts:
            return False, "invalid_path"

        anchor = Path(self._normalize_drive_case(parts[0]))
        try:
            st = os.lstat(anchor)
        except FileNotFoundError:
            return False, "not_found"
        except (PermissionError, OSError):
            return False, "inaccessible"

        if stat.S_ISLNK(st.st_mode):
            return False, "reparse_point"
        if len(parts) == 1:
            if check_leaf and not stat.S_ISDIR(st.st_mode):
                return False, "not_a_directory"
            return True, None

        current = anchor
        tail_parts = parts[1:]
        for index, part in enumerate(tail_parts):
            current = current / part
            is_leaf = index == len(tail_parts) - 1
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                if is_leaf and not check_leaf:
                    return True, None
                return False, "not_found"
            except (PermissionError, OSError):
                return False, "inaccessible"

            if stat.S_ISLNK(st.st_mode) or (
                getattr(st, "st_file_attributes", 0)
                & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return False, "reparse_point"

        return True, None

    def is_excluded_relative(
        self,
        rel_path: str | Path,
        *,
        check_leaf_dir: bool = False,
    ) -> bool:
        """Return True if any directory segment in ``rel_path`` is internally excluded."""
        rel_str = str(rel_path)
        if not rel_str or rel_str == ".":
            return False
        parts = Path(rel_str).parts
        dir_parts = parts if check_leaf_dir else parts[:-1]
        for part in dir_parts:
            if not part or part in (".", "\\", "/"):
                continue
            part_cf = part.casefold()
            if (
                part.startswith(".")
                or part_cf in self._excluded_dirs
                or part_cf.endswith(self._excluded_dir_suffixes)
            ):
                return True
        return False

    def is_excluded_path(
        self,
        path: Path,
        base_root: Path | None = None,
        *,
        check_leaf_dir: bool = False,
    ) -> bool:
        """Return True if ``path`` traverses an internally excluded directory."""
        if base_root is not None and self.is_within_directory(path, base_root):
            rel = os.path.relpath(str(path), str(base_root))
            return self.is_excluded_relative(rel, check_leaf_dir=check_leaf_dir)

        parts = path.parts
        # Skip filesystem anchor ('C:\\' or '/') when checking segment names.
        check_parts = parts[1:] if parts and path.anchor else parts
        if not check_parts:
            return False
        return self.is_excluded_relative(
            Path(*check_parts), check_leaf_dir=check_leaf_dir
        )

    def is_supported_file(self, path: str | Path) -> bool:
        """Return True if ``path`` has a supported document extension (excluding Office ``~$`` temp files)."""
        raw = str(path)
        if os.path.basename(raw).startswith("~$"):
            return False
        return os.path.splitext(raw)[1].lower() in self.supported_extensions

    def _is_selection_excluded(self, normalized: Path) -> bool:
        """Check whether a candidate selected root is blocked by internal exclusions.

        When inside ``self.root_dir``, segments relative to ``self.root_dir`` are
        checked so OS temp/profile ancestors above ``self.root_dir`` do not block
        valid roots; outside ``self.root_dir``, the selected directory name itself
        is checked so drive roots and outside workspaces work while explicitly
        excluded folders (e.g. ``.git``, ``node_modules``) are still rejected.
        """
        if self.is_within_directory(normalized, self.root_dir):
            return self.is_excluded_path(
                normalized, base_root=self.root_dir, check_leaf_dir=True
            )
        if not normalized.name:
            return False
        return self.is_excluded_relative(normalized.name, check_leaf_dir=True)

    def validate_folder_selection(
        self,
        raw_path: str | Path,
    ) -> FolderValidationResult:
        """Validate a single parent folder selected by the user for monitoring."""
        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return FolderValidationResult(
                valid=False,
                reason="invalid_path",
            )

        if self._is_selection_excluded(normalized):
            return FolderValidationResult(
                valid=False,
                root_path=str(normalized),
                resolved_path=normalized,
                relative_path=self.to_relative(normalized),
                reason="excluded_directory",
            )

        safe, reason = self.inspect_chain(normalized, check_leaf=True)
        if not safe:
            return FolderValidationResult(
                valid=False,
                root_path=str(normalized),
                resolved_path=normalized,
                relative_path=self.to_relative(normalized),
                reason=reason,
            )

        try:
            st = os.lstat(normalized)
        except OSError:
            return FolderValidationResult(
                valid=False,
                root_path=str(normalized),
                resolved_path=normalized,
                relative_path=self.to_relative(normalized),
                reason="inaccessible",
            )

        if not stat.S_ISDIR(st.st_mode):
            return FolderValidationResult(
                valid=False,
                root_path=str(normalized),
                resolved_path=normalized,
                relative_path=self.to_relative(normalized),
                reason="not_a_directory",
            )

        try:
            with os.scandir(normalized) as entries:
                next(entries, None)
        except OSError:
            return FolderValidationResult(
                valid=False,
                root_path=str(normalized),
                resolved_path=normalized,
                relative_path=self.to_relative(normalized),
                reason="inaccessible",
            )

        canonical = self.canonicalize_existing_case(normalized)
        return FolderValidationResult(
            valid=True,
            root_path=str(canonical),
            resolved_path=canonical,
            relative_path=self.to_relative(canonical),
            reason=None,
            volume_id=stat_volume_id(canonical),
        )

    def classify_root_health(
        self,
        raw_path: str | Path | None,
        expected_volume_id: str | None = None,
    ) -> RootHealthResult:
        """Distinguish healthy, temporarily unavailable, and permanently invalid/moved roots."""
        if raw_path is None:
            return RootHealthResult(status="recovery_required", reason="not_configured")

        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return RootHealthResult(status="recovery_required", reason="invalid_path")

        if self._is_selection_excluded(normalized):
            return RootHealthResult(status="recovery_required", reason="excluded_directory")

        parts = normalized.parts
        if not parts:
            return RootHealthResult(status="recovery_required", reason="invalid_path")

        anchor = Path(self._normalize_drive_case(parts[0]))
        try:
            os.lstat(anchor)
        except FileNotFoundError:
            return RootHealthResult(
                status="temporarily_unavailable", reason="volume_disconnected"
            )
        except PermissionError:
            return RootHealthResult(
                status="temporarily_unavailable", reason="temporary_access_denied"
            )
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _WINDOWS_DRIVE_DISCONNECTED_ERRORS:
                return RootHealthResult(
                    status="temporarily_unavailable", reason="volume_disconnected"
                )
            return RootHealthResult(
                status="temporarily_unavailable", reason="temporary_access_denied"
            )

        # Drive/anchor exists; check segments down to the selected folder.
        safe, reason = self.inspect_chain(normalized, check_leaf=True)
        if not safe:
            if reason == "inaccessible":
                return RootHealthResult(
                    status="temporarily_unavailable", reason="temporary_access_denied"
                )
            return RootHealthResult(
                status="recovery_required", reason=reason or "root_missing_or_invalid"
            )

        try:
            st = os.lstat(normalized)
        except FileNotFoundError:
            return RootHealthResult(
                status="recovery_required", reason="root_missing_or_invalid"
            )
        except PermissionError:
            return RootHealthResult(
                status="temporarily_unavailable", reason="temporary_access_denied"
            )
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _WINDOWS_DRIVE_DISCONNECTED_ERRORS:
                return RootHealthResult(
                    status="temporarily_unavailable", reason="volume_disconnected"
                )
            return RootHealthResult(
                status="temporarily_unavailable", reason="temporary_access_denied"
            )

        if not stat.S_ISDIR(st.st_mode):
            return RootHealthResult(
                status="recovery_required", reason="not_a_directory"
            )

        try:
            with os.scandir(normalized) as entries:
                next(entries, None)
        except FileNotFoundError:
            return RootHealthResult(
                status="recovery_required", reason="root_missing_or_invalid"
            )
        except PermissionError:
            return RootHealthResult(
                status="temporarily_unavailable", reason="temporary_access_denied"
            )
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _WINDOWS_DRIVE_DISCONNECTED_ERRORS:
                return RootHealthResult(
                    status="temporarily_unavailable", reason="volume_disconnected"
                )
            return RootHealthResult(
                status="temporarily_unavailable", reason="temporary_access_denied"
            )

        actual_vol = stat_volume_id(normalized)
        expected_norm = normalize_volume_id(expected_volume_id)
        if expected_norm is not None and actual_vol is not None and actual_vol != expected_norm:
            return RootHealthResult(
                status="recovery_required",
                reason="volume_mismatch",
                volume_id=actual_vol,
            )

        canonical = self.canonicalize_existing_case(normalized)
        return RootHealthResult(
            status="healthy",
            resolved_path=canonical,
            volume_id=actual_vol,
        )

    def _coerce_single_root(
        self,
        selected_root: str | Path | Iterable[str | Path] | None,
    ) -> Path | None:
        if selected_root is None:
            return None
        if isinstance(selected_root, (str, Path)):
            return self.resolve_root_path(selected_root)
        roots = list(selected_root)
        if not roots:
            return None
        return self.resolve_root_path(roots[0])

    def is_path_monitored(
        self,
        raw_path: str | Path,
        selected_root: str | Path | Iterable[str | Path] | None,
        *,
        is_directory: bool = False,
        must_exist: bool = True,
    ) -> bool:
        """Return True if ``raw_path`` lies safely inside ``selected_root`` and is eligible."""
        root_abs = self._coerce_single_root(selected_root)
        if root_abs is None:
            return False

        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return False

        if not self.is_within_directory(normalized, root_abs):
            return False

        if not is_directory and os.path.normcase(str(normalized)) == os.path.normcase(
            str(root_abs)
        ):
            return False

        if self.is_excluded_path(
            normalized, base_root=root_abs, check_leaf_dir=is_directory
        ):
            return False

        safe, _ = self.inspect_chain(normalized, check_leaf=must_exist)
        if not safe:
            return False

        if not is_directory and not self.is_supported_file(normalized):
            return False

        return True
