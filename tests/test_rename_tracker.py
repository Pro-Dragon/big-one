"""Tests for the rename tracker module."""
import pytest

from service.rename_tracker import (
    RenameTracker,
    PendingRename,
)


class TestRenameTracker:

    def setup_method(self):
        self.tracker = RenameTracker()

    def test_old_then_new_correlates(self):
        """Old name followed by new name should
        return the pending rename."""
        self.tracker.old_name(
            file_id=100,
            parent_id=50,
            name="old.txt",
        )

        result = self.tracker.new_name(100)

        assert result is not None
        assert result.file_id == 100
        assert result.parent_id == 50
        assert result.old_name == "old.txt"

    def test_new_without_old_returns_none(self):
        """New name without prior old name should
        return None."""
        result = self.tracker.new_name(100)

        assert result is None

    def test_old_consumed_by_new(self):
        """After new_name consumes the pending
        rename, a second call returns None."""
        self.tracker.old_name(
            file_id=100,
            parent_id=50,
            name="old.txt",
        )

        self.tracker.new_name(100)
        result = self.tracker.new_name(100)

        assert result is None

    def test_multiple_files_tracked(self):
        """Multiple pending renames for different
        files should be independent."""
        self.tracker.old_name(
            file_id=100,
            parent_id=50,
            name="a.txt",
        )

        self.tracker.old_name(
            file_id=200,
            parent_id=60,
            name="b.txt",
        )

        r1 = self.tracker.new_name(100)
        r2 = self.tracker.new_name(200)

        assert r1.old_name == "a.txt"
        assert r2.old_name == "b.txt"

    def test_remove_clears_pending(self):
        """Explicit remove should clear pending."""
        self.tracker.old_name(
            file_id=100,
            parent_id=50,
            name="old.txt",
        )

        self.tracker.remove(100)

        result = self.tracker.new_name(100)
        assert result is None

    def test_remove_nonexistent_is_safe(self):
        """Removing a non-existent entry should
        not raise."""
        self.tracker.remove(999)

    def test_overwrite_old_name(self):
        """A second old_name for the same file_id
        should overwrite the first."""
        self.tracker.old_name(
            file_id=100,
            parent_id=50,
            name="first.txt",
        )

        self.tracker.old_name(
            file_id=100,
            parent_id=60,
            name="second.txt",
        )

        result = self.tracker.new_name(100)

        assert result.old_name == "second.txt"
        assert result.parent_id == 60


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
