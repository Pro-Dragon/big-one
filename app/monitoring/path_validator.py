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
    MONITOR_EXCLUDED_DIRS,
    SUPPORTED_EXTENSIONS,
)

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
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
else:
    _kernel32 = None
    _INVALID_HANDLE_VALUE = -1


@dataclass(frozen=True)
class FolderValidationResult:
    """Result of validating a user-selected monitoring folder."""

    valid: bool
    relative_path: str | None = None
    resolved_path: Path | None = None
    reason: str | None = None


class PathValidator:
    """Validates and normalizes paths strictly inside a fixed root boundary.

    All comparisons are case-insensitive on Windows, enforce strict path-segment
    boundaries (so ``DocumentsBackup`` is never treated as inside ``Documents``),
    block ``..`` traversal outside ``root_dir``, and reject symlinks, directory
    junctions, and NTFS reparse points.
    """

    def __init__(
        self,
        root_dir: str | Path | None = None,
        supported_extensions: Iterable[str] | None = None,
        excluded_dirs: Iterable[str] | None = None,
    ):
        base = Path(root_dir) if root_dir is not None else INDEX_ROOT_DIR
        self.root_dir = Path(os.path.normpath(os.path.abspath(str(base))))
        self._root_normcase = os.path.normcase(str(self.root_dir))
        self.supported_extensions = {
            ext.lower()
            for ext in (
                supported_extensions
                if supported_extensions is not None
                else SUPPORTED_EXTENSIONS
            )
        }
        self.excluded_dirs = {
            name.casefold()
            for name in (
                excluded_dirs
                if excluded_dirs is not None
                else MONITOR_EXCLUDED_DIRS
            )
        }

    def set_excluded_dirs(self, excluded_dirs: Iterable[str]) -> bool:
        """Replace excluded directory names atomically; return True if changed."""
        updated = {name.casefold() for name in excluded_dirs}
        if updated == self.excluded_dirs:
            return False
        self.excluded_dirs = updated
        return True

    def _is_drive_relative(self, raw_str: str) -> bool:
        """Return True for Windows drive-relative paths such as ``C:foo.txt``."""
        return (
            len(raw_str) >= 2
            and raw_str[0].isalpha()
            and raw_str[1] == ":"
            and (len(raw_str) == 2 or raw_str[2] not in ("\\", "/"))
        )

    def normalize_path(self, raw_path: str | Path) -> Path | None:
        """Normalize ``raw_path`` lexically and ensure it stays inside ``root_dir``.

        Returns ``None`` if the path is empty, invalid, or escapes ``root_dir``.
        Does not follow symlinks or directory junctions.
        """
        if raw_path is None:
            return None

        raw_str = str(raw_path)
        if not raw_str or raw_str.strip() == "" or "\x00" in raw_str:
            return None
        if self._is_drive_relative(raw_str):
            return None

        # Reject UNC paths when the configured root is not a UNC path.
        if (raw_str.startswith("\\\\") or raw_str.startswith("//")) and not (
            str(self.root_dir).startswith("\\\\")
        ):
            return None

        if os.path.isabs(raw_str):
            candidate_str = os.path.normpath(raw_str)
        else:
            candidate_str = os.path.normpath(
                os.path.join(str(self.root_dir), raw_str)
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

    def is_within_root(self, raw_path: str | Path) -> bool:
        """Return True if ``raw_path`` normalizes inside ``self.root_dir``."""
        return self.normalize_path(raw_path) is not None

    def to_relative(self, raw_path: str | Path) -> str | None:
        """Convert ``raw_path`` to a normalized path relative to ``self.root_dir``.

        Returns ``"."`` when ``raw_path`` refers to ``self.root_dir`` itself, or
        ``None`` if it lies outside ``self.root_dir``.
        """
        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return None
        if os.path.normcase(str(normalized)) == self._root_normcase:
            return "."
        return os.path.relpath(str(normalized), str(self.root_dir))

    def canonicalize_existing_case(self, normalized_path: Path) -> Path:
        """Resolve exact on-disk casing under ``root_dir`` without following links."""
        rel = self.to_relative(normalized_path)
        if rel is None or rel == "." or _kernel32 is None:
            return normalized_path

        current = self.root_dir
        find_data = wintypes.WIN32_FIND_DATAW()
        for part in Path(rel).parts:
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

    def resolve_relative(self, rel_path: str | Path) -> Path | None:
        """Resolve a stored relative path back to an absolute path inside ``root_dir``."""
        if rel_path is None:
            return None
        rel_str = str(rel_path)
        if not rel_str or rel_str.strip() == "" or "\x00" in rel_str:
            return None
        if os.path.isabs(rel_str) or self._is_drive_relative(rel_str):
            return None
        return self.normalize_path(rel_str)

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
        """Inspect ``root_dir`` and all path segments down to ``normalized_path``.

        Returns ``(True, None)`` if safe, or ``(False, reason)`` if any segment
        is a reparse point, missing, or inaccessible.
        """
        if self.is_reparse_point(self.root_dir):
            return False, "reparse_point"

        rel = self.to_relative(normalized_path)
        if rel is None:
            return False, "outside_root"

        if rel == ".":
            try:
                st = os.lstat(self.root_dir)
            except FileNotFoundError:
                return False, "not_found"
            except PermissionError:
                return False, "inaccessible"
            except OSError:
                return False, "inaccessible"
            if not stat.S_ISDIR(st.st_mode):
                return False, "not_a_directory"
            return True, None

        parts = Path(rel).parts
        current = self.root_dir
        for index, part in enumerate(parts):
            current = current / part
            is_leaf = index == len(parts) - 1
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                if is_leaf and not check_leaf:
                    return True, None
                return False, "not_found"
            except PermissionError:
                return False, "inaccessible"
            except OSError:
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
        """Return True if any directory segment in ``rel_path`` is excluded."""
        rel_str = str(rel_path)
        if rel_str == ".":
            return False
        parts = Path(rel_str).parts
        dir_parts = parts if check_leaf_dir else parts[:-1]
        for part in dir_parts:
            if part.startswith(".") or part.casefold() in self.excluded_dirs:
                return True
        return False

    def is_supported_file(self, path: str | Path) -> bool:
        """Return True if ``path`` has a supported document extension."""
        return os.path.splitext(str(path))[1].lower() in self.supported_extensions

    def validate_folder_selection(
        self,
        raw_path: str | Path,
    ) -> FolderValidationResult:
        """Validate a folder selected by the user for V1 monitoring."""
        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return FolderValidationResult(
                valid=False,
                reason="outside_root",
            )

        rel = self.to_relative(normalized)
        assert rel is not None

        if self.is_excluded_relative(rel, check_leaf_dir=True):
            return FolderValidationResult(
                valid=False,
                relative_path=rel,
                resolved_path=normalized,
                reason="excluded_directory",
            )

        safe, reason = self.inspect_chain(normalized, check_leaf=True)
        if not safe:
            return FolderValidationResult(
                valid=False,
                relative_path=rel,
                resolved_path=normalized,
                reason=reason,
            )

        try:
            st = os.lstat(normalized)
        except OSError:
            return FolderValidationResult(
                valid=False,
                relative_path=rel,
                resolved_path=normalized,
                reason="inaccessible",
            )

        if not stat.S_ISDIR(st.st_mode):
            return FolderValidationResult(
                valid=False,
                relative_path=rel,
                resolved_path=normalized,
                reason="not_a_directory",
            )

        try:
            with os.scandir(normalized) as entries:
                next(entries, None)
        except OSError:
            return FolderValidationResult(
                valid=False,
                relative_path=rel,
                resolved_path=normalized,
                reason="inaccessible",
            )

        canonical = self.canonicalize_existing_case(normalized)
        canonical_rel = self.to_relative(canonical) or rel

        return FolderValidationResult(
            valid=True,
            relative_path=canonical_rel,
            resolved_path=canonical,
            reason=None,
        )

    def collapse_nested_selections(
        self,
        rel_paths: Iterable[str],
    ) -> list[str]:
        """Deduplicate and collapse nested folder selections to minimal roots."""
        normalized_rels: dict[str, str] = {}
        for item in rel_paths:
            resolved = self.resolve_relative(item)
            if resolved is None:
                continue
            canonical = self.canonicalize_existing_case(resolved)
            rel = self.to_relative(canonical)
            if rel is None:
                continue
            key = os.path.normcase(rel)
            normalized_rels.setdefault(key, rel)

        if "." in normalized_rels:
            return ["."]

        ordered = sorted(
            normalized_rels.values(),
            key=lambda rel: (len(Path(rel).parts), os.path.normcase(rel)),
        )

        roots: list[str] = []
        root_paths: list[Path] = []
        for rel in ordered:
            abs_path = self.root_dir / rel
            if any(
                self.is_within_directory(abs_path, existing)
                for existing in root_paths
            ):
                continue
            roots.append(rel)
            root_paths.append(abs_path)

        return roots

    def is_path_monitored(
        self,
        raw_path: str | Path,
        selected_rel_roots: Iterable[str],
        *,
        is_directory: bool = False,
        must_exist: bool = True,
    ) -> bool:
        """Return True if ``raw_path`` is inside selected folders, safe, and eligible."""
        normalized = self.normalize_path(raw_path)
        if normalized is None:
            return False

        rel = self.to_relative(normalized)
        if rel is None:
            return False

        if not is_directory and rel == ".":
            return False

        if self.is_excluded_relative(rel, check_leaf_dir=is_directory):
            return False

        in_selected = False
        for root_rel in selected_rel_roots:
            root_abs = self.resolve_relative(root_rel)
            if root_abs is not None and self.is_within_directory(
                normalized, root_abs
            ):
                in_selected = True
                break

        if not in_selected:
            return False

        safe, _ = self.inspect_chain(normalized, check_leaf=must_exist)
        if not safe:
            return False

        if not is_directory and not self.is_supported_file(normalized):
            return False

        return True
