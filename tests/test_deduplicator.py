"""Tests for the deduplicator module."""
import pytest

from service.deduplicator import Deduplicator
from service.models import Action, FileChange


class TestDeduplicator:

    def setup_method(self):
        self.dedup = Deduplicator()

    def test_single_index_passes_through(self):
        changes = [
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            )
        ]

        result = self.dedup.process(changes)

        assert len(result) == 1
        assert result[0].action == Action.INDEX

    def test_multiple_index_deduplicates(self):
        """INDEX INDEX INDEX -> INDEX"""
        changes = [
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            ),
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            ),
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            ),
        ]

        result = self.dedup.process(changes)

        assert len(result) == 1
        assert result[0].action == Action.INDEX

    def test_index_then_delete(self):
        """INDEX DELETE -> DELETE"""
        changes = [
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            ),
            FileChange(
                Action.DELETE, 100,
                r"C:\Users\a.txt",
            ),
        ]

        result = self.dedup.process(changes)

        assert len(result) == 1
        assert result[0].action == Action.DELETE

    def test_delete_then_index(self):
        """DELETE INDEX -> INDEX"""
        changes = [
            FileChange(
                Action.DELETE, 100,
                r"C:\Users\a.txt",
            ),
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            ),
        ]

        result = self.dedup.process(changes)

        assert len(result) == 1
        assert result[0].action == Action.INDEX

    def test_different_files_preserved(self):
        """Changes to different files are all kept."""
        changes = [
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\a.txt",
            ),
            FileChange(
                Action.INDEX, 200,
                r"C:\Users\b.txt",
            ),
            FileChange(
                Action.DELETE, 300,
                r"C:\Users\c.txt",
            ),
        ]

        result = self.dedup.process(changes)

        assert len(result) == 3

    def test_empty_input(self):
        result = self.dedup.process([])
        assert len(result) == 0

    def test_index_preserves_latest_path(self):
        """When a file is renamed then modified,
        the latest path should be preserved."""
        changes = [
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\old.txt",
            ),
            FileChange(
                Action.INDEX, 100,
                r"C:\Users\new.txt",
            ),
        ]

        result = self.dedup.process(changes)

        assert len(result) == 1
        assert result[0].path == r"C:\Users\new.txt"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
