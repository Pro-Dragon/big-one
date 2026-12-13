"""Tests for the change processor module.

All tests use an in-memory SQLite state store.
No Windows APIs needed.
"""
import os
import tempfile

import pytest

from service.change_processor import (
    ChangeProcessor,
)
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


class TestChangeProcessor:

    def setup_method(self):
        self.db_fd, self.db_path = (
            tempfile.mkstemp(suffix=".db")
        )
        os.close(self.db_fd)

        self.store = StateStore(self.db_path)
        self.processor = ChangeProcessor(
            self.store
        )

        # Seed a directory tree:
        #
        #   C:\Users (id=10)
        #     └── Dhanush (id=20)
        #           └── Documents (id=30)
        #                 ├── a.pdf (id=100)
        #                 └── sub (id=40, dir)
        #                       └── b.txt (id=200)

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
        self.store.upsert_file(
            100, 30, "a.pdf",
            r"C:\Users\Dhanush\Documents\a.pdf",
            False, 0,
        )
        self.store.upsert_file(
            40, 30, "sub",
            r"C:\Users\Dhanush\Documents\sub",
            True, 0,
        )
        self.store.upsert_file(
            200, 40, "b.txt",
            r"C:\Users\Dhanush\Documents\sub\b.txt",
            False, 0,
        )

    def teardown_method(self):
        self.store.close()
        os.unlink(self.db_path)

    # -------------------------------------------------
    # CREATE
    # -------------------------------------------------

    def test_file_create(self):
        """New file under a known parent should
        produce INDEX."""
        record = make_record(
            file_id=500,
            parent_id=30,
            filename="report.pdf",
            reason=USNReason.FILE_CREATE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 1
        assert changes[0].action == Action.INDEX
        assert changes[0].file_id == 500
        assert changes[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf"
        )

        # Should be persisted.
        stored = self.store.get_file(500)
        assert stored is not None
        assert stored.path == (
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf"
        )

    def test_file_create_unknown_parent(self):
        """File under unknown parent returns no
        changes."""
        record = make_record(
            file_id=500,
            parent_id=9999,
            filename="report.pdf",
            reason=USNReason.FILE_CREATE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 0

    # -------------------------------------------------
    # MODIFY
    # -------------------------------------------------

    def test_data_overwrite(self):
        """Modify of known file should produce
        INDEX."""
        record = make_record(
            file_id=100,
            parent_id=30,
            filename="a.pdf",
            reason=USNReason.DATA_OVERWRITE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 1
        assert changes[0].action == Action.INDEX
        assert changes[0].file_id == 100

    # -------------------------------------------------
    # DELETE
    # -------------------------------------------------

    def test_file_delete(self):
        """Delete of known file should produce
        DELETE and remove from state."""
        record = make_record(
            file_id=100,
            parent_id=30,
            filename="a.pdf",
            reason=USNReason.FILE_DELETE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 1
        assert changes[0].action == Action.DELETE
        assert changes[0].file_id == 100
        assert changes[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\a.pdf"
        )

        # Should be removed from state.
        assert self.store.get_file(100) is None

    def test_delete_unknown_file(self):
        """Delete of unknown file returns empty."""
        record = make_record(
            file_id=9999,
            parent_id=30,
            filename="ghost.txt",
            reason=USNReason.FILE_DELETE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 0

    # -------------------------------------------------
    # RENAME (file)
    # -------------------------------------------------

    def test_file_rename(self):
        """Rename old + new should produce INDEX
        with new path."""
        # Step 1: RENAME_OLD_NAME
        old_record = make_record(
            file_id=100,
            parent_id=30,
            filename="a.pdf",
            reason=USNReason.RENAME_OLD_NAME,
            usn=1000,
        )

        changes = self.processor.process_record(
            old_record
        )
        assert len(changes) == 0

        # Step 2: RENAME_NEW_NAME
        new_record = make_record(
            file_id=100,
            parent_id=30,
            filename="a_renamed.pdf",
            reason=USNReason.RENAME_NEW_NAME,
            usn=1001,
        )

        changes = self.processor.process_record(
            new_record
        )

        assert len(changes) == 1
        assert changes[0].action == Action.INDEX
        assert changes[0].path == (
            r"C:\Users\Dhanush"
            r"\Documents\a_renamed.pdf"
        )

        # State should be updated.
        stored = self.store.get_file(100)
        assert stored.name == "a_renamed.pdf"
        assert stored.path == (
            r"C:\Users\Dhanush"
            r"\Documents\a_renamed.pdf"
        )

    # -------------------------------------------------
    # DIRECTORY RENAME CASCADE
    # -------------------------------------------------

    def test_directory_rename_cascades(self):
        """Renaming a directory should update all
        descendant paths and emit INDEX events
        for them."""
        # Rename "Documents" (id=30) to "Work"
        old_record = make_record(
            file_id=30,
            parent_id=20,
            filename="Documents",
            reason=USNReason.RENAME_OLD_NAME,
            usn=2000,
            file_attributes=FILE_ATTR_DIRECTORY,
        )

        self.processor.process_record(old_record)

        new_record = make_record(
            file_id=30,
            parent_id=20,
            filename="Work",
            reason=USNReason.RENAME_NEW_NAME,
            usn=2001,
            file_attributes=FILE_ATTR_DIRECTORY,
        )

        changes = self.processor.process_record(
            new_record
        )

        # Should have: INDEX for "Work" itself,
        # plus INDEX for a.pdf, sub, and b.txt
        assert len(changes) >= 4

        # Verify the directory itself.
        dir_change = changes[0]
        assert dir_change.file_id == 30
        assert dir_change.path == (
            r"C:\Users\Dhanush\Work"
        )

        # Verify descendant paths updated.
        child_ids = {c.file_id for c in changes}
        assert 100 in child_ids  # a.pdf
        assert 40 in child_ids   # sub
        assert 200 in child_ids  # b.txt

        # Verify state is correct.
        a_pdf = self.store.get_file(100)
        assert a_pdf.path == (
            r"C:\Users\Dhanush\Work\a.pdf"
        )

        sub = self.store.get_file(40)
        assert sub.path == (
            r"C:\Users\Dhanush\Work\sub"
        )

        b_txt = self.store.get_file(200)
        assert b_txt.path == (
            r"C:\Users\Dhanush\Work\sub\b.txt"
        )

    # -------------------------------------------------
    # OUT-OF-SCOPE FILTERING
    # -------------------------------------------------

    def test_outside_root_ignored(self):
        """Events outside C:\\Users should be
        filtered out."""
        # Add a parent outside scope.
        self.store.upsert_file(
            5000, None, "Windows",
            r"C:\Windows", True, 0,
        )

        record = make_record(
            file_id=5001,
            parent_id=5000,
            filename="system.dll",
            reason=USNReason.FILE_CREATE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 0

    # -------------------------------------------------
    # CLOSE-ONLY
    # -------------------------------------------------

    def test_close_only_ignored(self):
        """CLOSE-only should produce no events."""
        record = make_record(
            file_id=100,
            parent_id=30,
            filename="a.pdf",
            reason=USNReason.CLOSE,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 0

    # -------------------------------------------------
    # DIRECTORY DETECTION
    # -------------------------------------------------

    def test_new_directory_detected(self):
        """FILE_CREATE with directory attributes
        should be stored as is_directory=True."""
        record = make_record(
            file_id=600,
            parent_id=30,
            filename="NewFolder",
            reason=USNReason.FILE_CREATE,
            file_attributes=FILE_ATTR_DIRECTORY,
        )

        changes = self.processor.process_record(
            record
        )

        assert len(changes) == 1

        stored = self.store.get_file(600)
        assert stored is not None
        assert stored.is_directory is True


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
