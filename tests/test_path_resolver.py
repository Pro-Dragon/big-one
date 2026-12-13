"""Tests for the path resolver module."""
import os
import tempfile

import pytest

from service.path_resolver import PathResolver
from service.state_store import StateStore


class TestPathResolver:

    def setup_method(self):
        self.db_fd, self.db_path = (
            tempfile.mkstemp(suffix=".db")
        )
        os.close(self.db_fd)

        self.store = StateStore(self.db_path)
        self.resolver = PathResolver(self.store)

    def teardown_method(self):
        self.store.close()
        os.unlink(self.db_path)

    def test_resolve_existing_file(self):
        """Known file_id should return its path."""
        self.store.upsert_file(
            file_id=100,
            parent_id=50,
            name="report.pdf",
            path=r"C:\Users\Dhanush\report.pdf",
            is_directory=False,
            last_usn=0,
        )

        result = self.resolver.resolve_existing(
            100
        )

        assert result == (
            r"C:\Users\Dhanush\report.pdf"
        )

    def test_resolve_existing_unknown(self):
        """Unknown file_id should return None."""
        result = self.resolver.resolve_existing(
            999
        )
        assert result is None

    def test_resolve_new_path(self):
        """New file with known parent should
        build correct path."""
        self.store.upsert_file(
            file_id=50,
            parent_id=None,
            name="Documents",
            path=r"C:\Users\Dhanush\Documents",
            is_directory=True,
            last_usn=0,
        )

        result = self.resolver.resolve_new_path(
            parent_id=50,
            filename="report.pdf",
        )

        assert result == (
            r"C:\Users\Dhanush"
            r"\Documents\report.pdf"
        )

    def test_resolve_new_unknown_parent(self):
        """New file with unknown parent should
        return None."""
        result = self.resolver.resolve_new_path(
            parent_id=999,
            filename="report.pdf",
        )
        assert result is None

    def test_resolve_prefers_existing(self):
        """resolve() should prefer an existing
        entry over constructing a new path."""
        self.store.upsert_file(
            file_id=50,
            parent_id=None,
            name="Documents",
            path=r"C:\Users\Dhanush\Documents",
            is_directory=True,
            last_usn=0,
        )

        self.store.upsert_file(
            file_id=100,
            parent_id=50,
            name="old_name.pdf",
            path=r"C:\Users\Dhanush\Documents"
            r"\old_name.pdf",
            is_directory=False,
            last_usn=0,
        )

        result = self.resolver.resolve(
            file_id=100,
            parent_id=50,
            filename="report.pdf",
        )

        # Should return the existing stored path.
        assert result == (
            r"C:\Users\Dhanush"
            r"\Documents\old_name.pdf"
        )

    def test_resolve_falls_back_to_new(self):
        """resolve() for unknown file_id should
        construct path from parent."""
        self.store.upsert_file(
            file_id=50,
            parent_id=None,
            name="Documents",
            path=r"C:\Users\Dhanush\Documents",
            is_directory=True,
            last_usn=0,
        )

        result = self.resolver.resolve(
            file_id=999,
            parent_id=50,
            filename="new_file.txt",
        )

        assert result == (
            r"C:\Users\Dhanush"
            r"\Documents\new_file.txt"
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
