"""End-to-end pipeline tests.

Tests the complete flow:
    USN records → ChangeProcessor → Deduplicator
    → final FileChange events

Uses synthetic USN records and an in-memory
SQLite state store. No Windows APIs needed.
"""
import os
import tempfile

import pytest

from service.change_processor import (
    ChangeProcessor,
)
from service.deduplicator import Deduplicator
from service.models import Action, FileChange
from service.state_store import StateStore
from service.usn_decoder import USNReason
from service.usn_reader import USNRecord


FILE_ATTR_NORMAL = 0x80
FILE_ATTR_DIRECTORY = 0x10


def make_record(
    file_id,
    parent_id,
    filename,
    reason,
    usn=1000,
    file_attributes=FILE_ATTR_NORMAL,
):
    return USNRecord(
        record_length=104,
        major_version=3,
        minor_version=0,
        file_id=file_id,
        parent_id=parent_id,
        usn=usn,
        reason=reason,
        file_attributes=file_attributes,
        filename=filename,
    )


class TestEndToEnd:
    """Full pipeline: synthetic USN records through
    the entire service pipeline."""

    def setup_method(self):
        self.db_fd, self.db_path = (
            tempfile.mkstemp(suffix=".db")
        )
        os.close(self.db_fd)

        self.store = StateStore(self.db_path)
        self.processor = ChangeProcessor(
            self.store
        )
        self.dedup = Deduplicator()

        # Seed initial state:
        #
        # C:\Users (id=10)
        #   └── Dhanush (id=20)
        #         └── Documents (id=30)

        self.store.upsert_file(
            10, None, "Users",
            r"C:\Users", True, 0,
        )
        self.store.upsert_file(
            20, 10, "Dhanush",
            r"C:\Users\Dhanush", True, 0,
        )
        self.store.upsert_file(
            30, 20, "Documents",
            r"C:\Users\Dhanush\Documents",
            True, 0,
        )

    def teardown_method(self):
        self.store.close()
        os.unlink(self.db_path)

    def _process_batch(self, records):
        """Run a batch of records through the full
        pipeline and return deduplicated changes."""
        all_changes = []

        for record in records:
            changes = (
                self.processor.process_record(
                    record
                )
            )
            all_changes.extend(changes)

        return self.dedup.process(all_changes)

    # -------------------------------------------------
    # Scenario 1: Create a file
    # -------------------------------------------------

    def test_create_file(self):
        records = [
            make_record(
                500, 30, "report.pdf",
                USNReason.FILE_CREATE,
                usn=100,
            ),
        ]

        result = self._process_batch(records)

        assert len(result) == 1
        assert result[0].action == Action.INDEX
        assert result[0].file_id == 500
        assert result[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf"
        )

    # -------------------------------------------------
    # Scenario 2: Create then modify (many USN
    # records) → single INDEX
    # -------------------------------------------------

    def test_create_then_modify_deduplicates(self):
        records = [
            make_record(
                500, 30, "report.pdf",
                USNReason.FILE_CREATE,
                usn=100,
            ),
            make_record(
                500, 30, "report.pdf",
                USNReason.DATA_EXTEND,
                usn=101,
            ),
            make_record(
                500, 30, "report.pdf",
                USNReason.DATA_OVERWRITE,
                usn=102,
            ),
            make_record(
                500, 30, "report.pdf",
                USNReason.CLOSE,
                usn=103,
            ),
        ]

        result = self._process_batch(records)

        # Should produce a single INDEX.
        assert len(result) == 1
        assert result[0].action == Action.INDEX
        assert result[0].file_id == 500

    # -------------------------------------------------
    # Scenario 3: Modify an existing file
    # -------------------------------------------------

    def test_modify_existing_file(self):
        # First create it.
        self.store.upsert_file(
            500, 30, "report.pdf",
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf",
            False, 0,
        )

        records = [
            make_record(
                500, 30, "report.pdf",
                USNReason.DATA_OVERWRITE,
                usn=200,
            ),
            make_record(
                500, 30, "report.pdf",
                (
                    USNReason.DATA_EXTEND
                    | USNReason.CLOSE
                ),
                usn=201,
            ),
        ]

        result = self._process_batch(records)

        assert len(result) == 1
        assert result[0].action == Action.INDEX
        assert result[0].file_id == 500

    # -------------------------------------------------
    # Scenario 4: Delete a file
    # -------------------------------------------------

    def test_delete_file(self):
        self.store.upsert_file(
            500, 30, "report.pdf",
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf",
            False, 0,
        )

        records = [
            make_record(
                500, 30, "report.pdf",
                USNReason.FILE_DELETE,
                usn=300,
            ),
        ]

        result = self._process_batch(records)

        assert len(result) == 1
        assert result[0].action == Action.DELETE
        assert result[0].file_id == 500
        assert result[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf"
        )

    # -------------------------------------------------
    # Scenario 5: Create then delete → DELETE
    # -------------------------------------------------

    def test_create_then_delete(self):
        records = [
            make_record(
                500, 30, "report.pdf",
                USNReason.FILE_CREATE,
                usn=100,
            ),
            make_record(
                500, 30, "report.pdf",
                USNReason.FILE_DELETE,
                usn=101,
            ),
        ]

        result = self._process_batch(records)

        assert len(result) == 1
        assert result[0].action == Action.DELETE

    # -------------------------------------------------
    # Scenario 6: Rename a file
    # -------------------------------------------------

    def test_rename_file(self):
        self.store.upsert_file(
            500, 30, "old.pdf",
            r"C:\Users\Dhanush"
            r"\Documents\old.pdf",
            False, 0,
        )

        records = [
            make_record(
                500, 30, "old.pdf",
                USNReason.RENAME_OLD_NAME,
                usn=400,
            ),
            make_record(
                500, 30, "new.pdf",
                USNReason.RENAME_NEW_NAME,
                usn=401,
            ),
        ]

        result = self._process_batch(records)

        assert len(result) == 1
        assert result[0].action == Action.INDEX
        assert result[0].file_id == 500
        assert result[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\new.pdf"
        )

    # -------------------------------------------------
    # Scenario 7: Rename a directory → cascade
    # -------------------------------------------------

    def test_rename_directory_cascade(self):
        # Add children under Documents.
        self.store.upsert_file(
            100, 30, "a.pdf",
            r"C:\Users\Dhanush\Documents\a.pdf",
            False, 0,
        )
        self.store.upsert_file(
            200, 30, "b.txt",
            r"C:\Users\Dhanush\Documents\b.txt",
            False, 0,
        )

        records = [
            make_record(
                30, 20, "Documents",
                USNReason.RENAME_OLD_NAME,
                usn=500,
                file_attributes=(
                    FILE_ATTR_DIRECTORY
                ),
            ),
            make_record(
                30, 20, "Work",
                USNReason.RENAME_NEW_NAME,
                usn=501,
                file_attributes=(
                    FILE_ATTR_DIRECTORY
                ),
            ),
        ]

        result = self._process_batch(records)

        # Directory + 2 children = 3 INDEX events.
        assert len(result) >= 3

        ids = {c.file_id for c in result}
        assert 30 in ids
        assert 100 in ids
        assert 200 in ids

        # Check final paths.
        a = self.store.get_file(100)
        assert a.path == (
            r"C:\Users\Dhanush\Work\a.pdf"
        )

        b = self.store.get_file(200)
        assert b.path == (
            r"C:\Users\Dhanush\Work\b.txt"
        )

    # -------------------------------------------------
    # Scenario 8: Create a directory then a file
    # inside it
    # -------------------------------------------------

    def test_create_directory_then_file_inside(self):
        # Create directory.
        records = [
            make_record(
                600, 30, "NewFolder",
                USNReason.FILE_CREATE,
                usn=600,
                file_attributes=(
                    FILE_ATTR_DIRECTORY
                ),
            ),
        ]

        self._process_batch(records)

        # Now create a file inside it.
        records = [
            make_record(
                700, 600, "inside.txt",
                USNReason.FILE_CREATE,
                usn=601,
            ),
        ]

        result = self._process_batch(records)

        assert len(result) == 1
        assert result[0].action == Action.INDEX
        assert result[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\NewFolder\inside.txt"
        )

    # -------------------------------------------------
    # Scenario 9: Modify a file inside a renamed
    # directory
    # -------------------------------------------------

    def test_modify_file_after_dir_rename(self):
        self.store.upsert_file(
            100, 30, "a.pdf",
            r"C:\Users\Dhanush\Documents\a.pdf",
            False, 0,
        )

        # Rename Documents → Work.
        rename_records = [
            make_record(
                30, 20, "Documents",
                USNReason.RENAME_OLD_NAME,
                usn=700,
                file_attributes=(
                    FILE_ATTR_DIRECTORY
                ),
            ),
            make_record(
                30, 20, "Work",
                USNReason.RENAME_NEW_NAME,
                usn=701,
                file_attributes=(
                    FILE_ATTR_DIRECTORY
                ),
            ),
        ]

        self._process_batch(rename_records)

        # Now modify a.pdf inside the renamed dir.
        modify_records = [
            make_record(
                100, 30, "a.pdf",
                USNReason.DATA_OVERWRITE,
                usn=702,
            ),
        ]

        result = self._process_batch(
            modify_records
        )

        assert len(result) == 1
        assert result[0].action == Action.INDEX
        assert result[0].path == (
            r"C:\Users\Dhanush\Work\a.pdf"
        )

    # -------------------------------------------------
    # Scenario 10: Checkpoint persistence
    # -------------------------------------------------

    def test_checkpoint_persistence(self):
        self.store.save_checkpoint(
            volume=r"\\.\C:",
            journal_id=12345,
            last_usn=67890,
        )

        cp = self.store.get_checkpoint(
            r"\\.\C:"
        )

        assert cp is not None
        assert cp["journal_id"] == 12345
        assert cp["last_usn"] == 67890

        # Update checkpoint.
        self.store.save_checkpoint(
            volume=r"\\.\C:",
            journal_id=12345,
            last_usn=99999,
        )

        cp = self.store.get_checkpoint(
            r"\\.\C:"
        )

        assert cp["last_usn"] == 99999

    # -------------------------------------------------
    # Scenario 11: Multiple files in one batch
    # -------------------------------------------------

    def test_mixed_batch(self):
        """Multiple different files in one batch
        should all be processed correctly."""
        self.store.upsert_file(
            100, 30, "existing.txt",
            r"C:\Users\Dhanush"
            r"\Documents\existing.txt",
            False, 0,
        )

        records = [
            # Create new file.
            make_record(
                500, 30, "new.pdf",
                USNReason.FILE_CREATE,
                usn=800,
            ),
            # Modify existing file.
            make_record(
                100, 30, "existing.txt",
                USNReason.DATA_OVERWRITE,
                usn=801,
            ),
            # Delete existing file.
            make_record(
                100, 30, "existing.txt",
                USNReason.FILE_DELETE,
                usn=802,
            ),
        ]

        result = self._process_batch(records)

        # File 500 → INDEX, File 100 → DELETE.
        assert len(result) == 2

        by_id = {c.file_id: c for c in result}

        assert by_id[500].action == Action.INDEX
        assert by_id[100].action == Action.DELETE


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
