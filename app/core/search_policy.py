from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import threading

_STATE_RECOVERY_STATE = "recovery_state"
_STATE_ROOT_GENERATION = "root_generation"
_STATE_SEARCHABLE_GENERATION = "searchable_generation"

RECOVERY_UNCONFIGURED = "UNCONFIGURED"
RECOVERY_ACTIVE = "ACTIVE"
RECOVERY_TEMP_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"
RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
RECOVERY_SAME_VOLUME = "RECOVERING_SAME_VOLUME"
RECOVERY_CROSS_VOLUME = "RECOVERING_CROSS_VOLUME"
RECOVERY_CLEANING_OBSOLETE = "CLEANING_OBSOLETE"

_INCOMPLETE_RECOVERY_STATES = (
    RECOVERY_TEMP_UNAVAILABLE,
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_CROSS_VOLUME,
)

RECOVERY_SEARCH_DISABLED_STATES = frozenset({
    RECOVERY_REQUIRED,
    RECOVERY_SAME_VOLUME,
    RECOVERY_CROSS_VOLUME,
    RECOVERY_CLEANING_OBSOLETE,
})


class SearchUnavailableError(RuntimeError):
    """Raised when search is disabled because root recovery or cleanup is active."""

    def __init__(
        self,
        recovery_state: str,
        reason: str = "recovery_in_progress",
        message: str | None = None,
    ):
        self.recovery_state = recovery_state
        self.reason = reason
        self.message = message or (
            f"Search is temporarily unavailable while root recovery is {recovery_state}."
        )
        super().__init__(self.message)


class InFlightSearchGate:
    """Process-local gate coordinating active searches with recovery transitions."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = 0
        self._blocking = False

    def enter_search(
        self,
        *,
        recovery_state: str | None = None,
        reason: str = "recovery_in_progress",
        message: str | None = None,
    ) -> None:
        with self._cond:
            if self._blocking:
                raise SearchUnavailableError(
                    recovery_state or RECOVERY_REQUIRED,
                    reason=reason,
                    message=message
                    or "Search is temporarily unavailable because root recovery is starting.",
                )
            self._active += 1

    def exit_search(self) -> None:
        with self._cond:
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()

    def begin_recovery(self, timeout: float | None = None) -> bool:
        """Reject new searches immediately and wait for already-running searches."""
        import time

        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            self._blocking = True
            while self._active > 0:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(timeout=remaining)
            return True

    def end_recovery(self) -> None:
        with self._cond:
            self._blocking = False
            self._cond.notify_all()

    def is_blocking(self) -> bool:
        with self._cond:
            return self._blocking

    def active_count(self) -> int:
        with self._cond:
            return self._active


_GATES_GUARD = threading.Lock()
_DB_SEARCH_GATES: dict[str, InFlightSearchGate] = {}


def canonical_db_key(db_path: str | Path) -> str:
    raw = Path(os.path.normpath(os.path.abspath(str(db_path))))
    try:
        resolved = raw.resolve(strict=False)
    except OSError:
        resolved = raw
    return os.path.normcase(os.path.normpath(str(resolved)))


def get_search_gate(db_path: str | Path) -> InFlightSearchGate:
    """Return the shared in-process ``InFlightSearchGate`` bound to ``db_path``."""
    key = canonical_db_key(db_path)
    with _GATES_GUARD:
        gate = _DB_SEARCH_GATES.get(key)
        if gate is None:
            gate = InFlightSearchGate()
            _DB_SEARCH_GATES[key] = gate
        return gate


def get_search_gate_for_connection(
    conn: sqlite3.Connection | None,
) -> InFlightSearchGate | None:
    if conn is None:
        return None
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if len(row) >= 3 and row[1] == "main" and row[2]:
            return get_search_gate(str(row[2]))
    return None


@dataclass(frozen=True)
class SearchEligibility:
    """Authoritative search-generation & availability policy derived from SQLite state."""

    enforced: bool
    searchable_generation: int | None
    recovery_state: str | None
    root_generation: int | None
    search_enabled: bool = True
    unavailable_reason: str | None = None
    unavailable_message: str | None = None


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _has_column(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    cols = {
        row[1]
        for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    }
    return column_name in cols


def resolve_doc_generation_column(conn: sqlite3.Connection | None) -> str:
    """Return ``search_generation`` when present on ``doc_info``, else ``root_generation``."""
    if conn is not None and _table_exists(conn, "doc_info"):
        if _has_column(conn, "doc_info", "search_generation"):
            return "search_generation"
        return "root_generation"
    return "search_generation"


def _parse_int(raw: str | None, default: int = 0) -> int:
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def derive_legacy_searchable_generation(
    conn: sqlite3.Connection,
    recovery_state: str,
    root_generation: int,
) -> int:
    """Derive ``searchable_generation`` for DBs created before explicit tracking."""
    if recovery_state in _INCOMPLETE_RECOVERY_STATES and _table_exists(conn, "doc_info"):
        gen_col = (
            "search_generation"
            if _has_column(conn, "doc_info", "search_generation")
            else "root_generation"
        )
        row = conn.execute(
            f"SELECT MAX({gen_col}) FROM doc_info WHERE root_generation < ?",
            (int(root_generation),),
        ).fetchone()
        if row is not None and row[0] is not None:
            return int(row[0])
        return max(0, int(root_generation) - 1)
    return int(root_generation)


def describe_search_availability(recovery_state: str | None) -> tuple[bool, str | None, str | None]:
    """Return ``(search_enabled, reason, message)`` for ``recovery_state``."""
    if recovery_state not in RECOVERY_SEARCH_DISABLED_STATES:
        return True, None, None
    if recovery_state == RECOVERY_REQUIRED:
        return (
            False,
            "recovery_required",
            "Search is disabled until root recovery completes and a valid folder is selected.",
        )
    if recovery_state == RECOVERY_CLEANING_OBSOLETE:
        return (
            False,
            "recovery_cleanup_in_progress",
            "Search is temporarily disabled while obsolete recovery cleanup finishes.",
        )
    return (
        False,
        "recovery_in_progress",
        f"Search is temporarily disabled while root recovery is in progress ({recovery_state}).",
    )


def resolve_search_eligibility(conn: sqlite3.Connection | None) -> SearchEligibility:
    """Return the single authoritative search eligibility policy for ``conn``."""
    if conn is None or not _table_exists(conn, "monitoring_state"):
        return SearchEligibility(
            enforced=False,
            searchable_generation=None,
            recovery_state=None,
            root_generation=None,
            search_enabled=True,
        )

    rows = conn.execute(
        "SELECT key, value FROM monitoring_state WHERE key IN (?, ?, ?)",
        (_STATE_RECOVERY_STATE, _STATE_ROOT_GENERATION, _STATE_SEARCHABLE_GENERATION),
    ).fetchall()
    state_map = {str(r[0]): str(r[1]) for r in rows}

    root_gen = _parse_int(state_map.get(_STATE_ROOT_GENERATION), 0)
    recovery_state = state_map.get(_STATE_RECOVERY_STATE)
    if recovery_state is None:
        selected = conn.execute(
            "SELECT value FROM monitoring_state WHERE key = 'selected_root'"
        ).fetchone()
        recovery_state = RECOVERY_ACTIVE if (selected and selected[0]) else RECOVERY_UNCONFIGURED

    raw_searchable = state_map.get(_STATE_SEARCHABLE_GENERATION)
    if raw_searchable is not None:
        searchable_gen = _parse_int(raw_searchable, root_gen)
    else:
        searchable_gen = derive_legacy_searchable_generation(
            conn, recovery_state, root_gen
        )

    enabled, reason, message = describe_search_availability(recovery_state)
    return SearchEligibility(
        enforced=True,
        searchable_generation=searchable_gen,
        recovery_state=recovery_state,
        root_generation=root_gen,
        search_enabled=enabled,
        unavailable_reason=reason,
        unavailable_message=message,
    )


def assert_search_available(conn: sqlite3.Connection | None) -> SearchEligibility:
    """Validate that search is permitted right now, else raise ``SearchUnavailableError``."""
    eligibility = resolve_search_eligibility(conn)
    if eligibility.enforced and not eligibility.search_enabled:
        raise SearchUnavailableError(
            eligibility.recovery_state or RECOVERY_REQUIRED,
            reason=eligibility.unavailable_reason or "recovery_in_progress",
            message=eligibility.unavailable_message,
        )
    gate = get_search_gate_for_connection(conn)
    if gate is not None and gate.is_blocking():
        raise SearchUnavailableError(
            eligibility.recovery_state or RECOVERY_REQUIRED,
            reason="recovery_starting",
            message="Search is temporarily disabled because root recovery is starting.",
        )
    return eligibility


def resolve_eligible_document_ids(
    conn: sqlite3.Connection | None,
    *,
    require_available: bool = True,
    allow_unfiltered_when_all_eligible: bool = False,
) -> tuple[SearchEligibility, list[int] | None]:
    """Return ``(eligibility, allowed_doc_ids)`` for vector pre-filtering.

    When ``allow_unfiltered_when_all_eligible=True``, returns ``None`` in normal
    ``ACTIVE`` state if every row in ``doc_info`` belongs to ``searchable_generation``
    and no non-terminal ``operation_journal`` rows exist. This lets LanceDB run a
    single unfiltered scan instead of batching thousands of IDs in ``IN (...)`` clauses
    while ``retrive_docs()`` still enforces ``search_generation`` on SQLite rows.
    """
    eligibility = (
        assert_search_available(conn)
        if require_available
        else resolve_search_eligibility(conn)
    )
    if not eligibility.enforced or conn is None or not _table_exists(conn, "doc_info"):
        return eligibility, None

    gen_col = (
        "search_generation"
        if _has_column(conn, "doc_info", "search_generation")
        else "root_generation"
    )
    if (
        allow_unfiltered_when_all_eligible
        and eligibility.recovery_state == RECOVERY_ACTIVE
        and eligibility.searchable_generation is not None
    ):
        has_other_gen = conn.execute(
            f"SELECT 1 FROM doc_info WHERE {gen_col} != ? LIMIT 1",
            (int(eligibility.searchable_generation),),
        ).fetchone()
        has_active_journal = False
        if has_other_gen is None and _table_exists(conn, "operation_journal"):
            jrow = conn.execute(
                "SELECT 1 FROM operation_journal WHERE phase NOT IN ('DONE', 'ROLLED_BACK') LIMIT 1"
            ).fetchone()
            has_active_journal = jrow is not None
        if has_other_gen is None and not has_active_journal:
            return eligibility, None

    rows = conn.execute(
        f"SELECT id FROM doc_info WHERE {gen_col} = ? ORDER BY id",
        (int(eligibility.searchable_generation),),
    ).fetchall()
    return eligibility, [int(r[0]) for r in rows]

