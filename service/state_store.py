import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from service.models import FileState


class StateStore:

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.connection = sqlite3.connect(
            self.db_path,
            timeout=30,
        )

        self.connection.execute(
            "PRAGMA foreign_keys = ON"
        )

        self._create_tables()

    def _create_tables(self):
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS file_state (
                file_id       TEXT PRIMARY KEY,
                parent_id     TEXT,
                name          TEXT NOT NULL,
                path          TEXT NOT NULL,
                is_directory  INTEGER NOT NULL,
                last_usn      TEXT NOT NULL DEFAULT '0'
            );

            CREATE INDEX IF NOT EXISTS
            idx_file_state_parent
            ON file_state(parent_id);


            CREATE TABLE IF NOT EXISTS usn_checkpoint (
                volume          TEXT PRIMARY KEY,
                journal_id      TEXT NOT NULL,
                last_usn        TEXT NOT NULL,
                last_sync_time  TEXT NOT NULL
            );
            """
        )

        self.connection.commit()

    # ---------------------------------------------------------
    # FILE STATE
    # ---------------------------------------------------------

    def upsert_file(
        self,
        file_id: int,
        parent_id: int | None,
        name: str,
        path: str,
        is_directory: bool,
        last_usn: int = 0,
    ):
        self.connection.execute(
            """
            INSERT INTO file_state (
                file_id,
                parent_id,
                name,
                path,
                is_directory,
                last_usn
            )
            VALUES (?, ?, ?, ?, ?, ?)

            ON CONFLICT(file_id)
            DO UPDATE SET
                parent_id = excluded.parent_id,
                name = excluded.name,
                path = excluded.path,
                is_directory = excluded.is_directory,
                last_usn = excluded.last_usn
            """,
            (
                str(file_id),
                None if parent_id is None else str(parent_id),
                name,
                path,
                int(is_directory),
                str(last_usn),
            ),
        )

        self.connection.commit()

    def upsert_file_batch(
        self,
        entries: list[tuple],
    ):
        """Batch upsert for bootstrap performance.

        Each entry: (file_id, parent_id, name, path,
                     is_directory, last_usn)
        """
        rows = [
            (
                str(e[0]),
                None if e[1] is None else str(e[1]),
                e[2],
                e[3],
                int(e[4]),
                str(e[5]),
            )
            for e in entries
        ]

        self.connection.executemany(
            """
            INSERT INTO file_state (
                file_id,
                parent_id,
                name,
                path,
                is_directory,
                last_usn
            )
            VALUES (?, ?, ?, ?, ?, ?)

            ON CONFLICT(file_id)
            DO UPDATE SET
                parent_id = excluded.parent_id,
                name = excluded.name,
                path = excluded.path,
                is_directory = excluded.is_directory,
                last_usn = excluded.last_usn
            """,
            rows,
        )

        self.connection.commit()

    def get_file(self, file_id: int) -> FileState | None:
        cursor = self.connection.execute(
            """
            SELECT
                file_id,
                parent_id,
                name,
                path,
                is_directory,
                last_usn
            FROM file_state
            WHERE file_id = ?
            """,
            (str(file_id),),
        )

        row = cursor.fetchone()

        if row is None:
            return None

        return FileState(
            file_id=int(row[0]),
            parent_id=None if row[1] is None else int(row[1]),
            name=row[2],
            path=row[3],
            is_directory=bool(row[4]),
            last_usn=int(row[5]),
        )

    def get_path(self, file_id: int) -> str | None:
        file = self.get_file(file_id)

        if file is None:
            return None

        return file.path

    def delete_file(self, file_id: int):
        self.connection.execute(
            """
            DELETE FROM file_state
            WHERE file_id = ?
            """,
            (str(file_id),),
        )

        self.connection.commit()

    def get_children(
        self,
        parent_id: int,
    ) -> list[FileState]:
        """Get all direct children of a directory."""
        cursor = self.connection.execute(
            """
            SELECT
                file_id,
                parent_id,
                name,
                path,
                is_directory,
                last_usn
            FROM file_state
            WHERE parent_id = ?
            """,
            (str(parent_id),),
        )

        return [
            FileState(
                file_id=int(row[0]),
                parent_id=(
                    None if row[1] is None
                    else int(row[1])
                ),
                name=row[2],
                path=row[3],
                is_directory=bool(row[4]),
                last_usn=int(row[5]),
            )
            for row in cursor.fetchall()
        ]

    def update_descendant_paths(
        self,
        old_prefix: str,
        new_prefix: str,
    ):
        """Bulk-update paths after a directory rename.

        Uses SQL REPLACE for efficiency.
        """
        self.connection.execute(
            """
            UPDATE file_state
            SET path = ? || SUBSTR(path, ? + 1)
            WHERE path LIKE ? || '%'
              AND path != ?
            """,
            (
                new_prefix,
                len(old_prefix),
                old_prefix,
                new_prefix,
            ),
        )

        self.connection.commit()

    def clear_all_state(self):
        """Remove all file_state entries.

        Used before a full rescan.
        """
        self.connection.execute(
            "DELETE FROM file_state"
        )

        self.connection.execute(
            "DELETE FROM usn_checkpoint"
        )

        self.connection.commit()

    def count_files(self) -> int:
        """Return total number of tracked entries."""
        cursor = self.connection.execute(
            "SELECT COUNT(*) FROM file_state"
        )

        return cursor.fetchone()[0]

    # ---------------------------------------------------------
    # CHECKPOINT
    # ---------------------------------------------------------

    def get_checkpoint(self, volume: str):
        cursor = self.connection.execute(
            """
            SELECT
                journal_id,
                last_usn,
                last_sync_time
            FROM usn_checkpoint
            WHERE volume = ?
            """,
            (volume,),
        )

        row = cursor.fetchone()

        if row is None:
            return None

        return {
            "journal_id": int(row[0]),
            "last_usn": int(row[1]),
            "last_sync_time": row[2],
        }

    def save_checkpoint(
        self,
        volume: str,
        journal_id: int,
        last_usn: int,
    ):
        timestamp = datetime.now(
            timezone.utc
        ).isoformat()

        self.connection.execute(
            """
            INSERT INTO usn_checkpoint (
                volume,
                journal_id,
                last_usn,
                last_sync_time
            )
            VALUES (?, ?, ?, ?)

            ON CONFLICT(volume)
            DO UPDATE SET
                journal_id = excluded.journal_id,
                last_usn = excluded.last_usn,
                last_sync_time = excluded.last_sync_time
            """,
            (
                volume,
                str(journal_id),
                str(last_usn),
                timestamp,
            ),
        )

        self.connection.commit()

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None