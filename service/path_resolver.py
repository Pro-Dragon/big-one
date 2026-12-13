from pathlib import Path

from service.models import FileState
from service.state_store import StateStore


class PathResolver:

    def __init__(self, state_store: StateStore):
        self.state_store = state_store

    def resolve_new_path(
        self,
        parent_id: int,
        filename: str,
    ) -> str | None:

        parent = self.state_store.get_file(parent_id)

        if parent is None:
            return None

        return str(
            Path(parent.path) / filename
        )

    def resolve_existing(
        self,
        file_id: int,
    ) -> str | None:

        return self.state_store.get_path(file_id)

    def resolve(
        self,
        file_id: int,
        parent_id: int,
        filename: str,
    ) -> str | None:

        # Existing file.
        existing = self.resolve_existing(file_id)

        if existing is not None:
            return existing

        # New file.
        return self.resolve_new_path(
            parent_id,
            filename,
        )