import logging

from service.config import (
    FILE_ATTRIBUTE_DIRECTORY,
    ROOT_PATH_STR,
)
from service.models import Action, FileChange
from service.normalizer import normalize
from service.path_resolver import PathResolver
from service.rename_tracker import RenameTracker
from service.state_store import StateStore
from service.usn_decoder import USNReason


logger = logging.getLogger("BigOneService")


class ChangeProcessor:

    def __init__(
        self,
        state_store: StateStore,
    ):
        self.state_store = state_store
        self.path_resolver = PathResolver(
            state_store
        )
        self.rename_tracker = RenameTracker()

    def _is_in_scope(self, path: str) -> bool:
        """Check if a path is under C:\\Users."""
        return path.upper().startswith(
            ROOT_PATH_STR
        )

    def _is_directory(self, record) -> bool:
        """Check if the USN record refers to a
        directory using file_attributes."""
        return bool(
            record.file_attributes
            & FILE_ATTRIBUTE_DIRECTORY
        )

    def process_record(
        self,
        record,
    ) -> list[FileChange]:
        """Process a single USN record.

        Returns a list of FileChange events.
        Usually 0 or 1, but directory renames
        can produce multiple events for children.
        """
        reasons = USNReason(record.reason)

        # -------------------------------------------------
        # DELETE
        # -------------------------------------------------

        if reasons & USNReason.FILE_DELETE:

            old_state = self.state_store.get_file(
                record.file_id
            )

            if old_state is None:
                return []

            if not self._is_in_scope(
                old_state.path
            ):
                return []

            self.state_store.delete_file(
                record.file_id
            )

            return [
                FileChange(
                    action=Action.DELETE,
                    file_id=old_state.file_id,
                    path=old_state.path,
                    name=old_state.name,
                    parent_id=old_state.parent_id,
                )
            ]

        # -------------------------------------------------
        # RENAME OLD
        # -------------------------------------------------

        if reasons & USNReason.RENAME_OLD_NAME:

            self.rename_tracker.old_name(
                file_id=record.file_id,
                parent_id=record.parent_id,
                name=record.filename,
            )

            return []

        # -------------------------------------------------
        # RENAME NEW
        # -------------------------------------------------

        if reasons & USNReason.RENAME_NEW_NAME:

            self.rename_tracker.new_name(
                record.file_id
            )

            path = (
                self.path_resolver.resolve_new_path(
                    record.parent_id,
                    record.filename,
                )
            )

            if path is None:
                return []

            if not self._is_in_scope(path):
                return []

            old_state = self.state_store.get_file(
                record.file_id
            )

            is_directory = (
                old_state.is_directory
                if old_state
                else self._is_directory(record)
            )

            old_path = (
                old_state.path
                if old_state
                else None
            )

            # Update the entry itself.
            self.state_store.upsert_file(
                file_id=record.file_id,
                parent_id=record.parent_id,
                name=record.filename,
                path=path,
                is_directory=is_directory,
                last_usn=record.usn,
            )

            changes = [
                FileChange(
                    action=Action.INDEX,
                    file_id=record.file_id,
                    path=path,
                    name=record.filename,
                    parent_id=record.parent_id,
                )
            ]

            # Directory rename cascade.
            if is_directory and old_path:
                changes.extend(
                    self._cascade_directory_rename(
                        record.file_id,
                        old_path,
                        path,
                    )
                )

            return changes

        # -------------------------------------------------
        # NORMAL CREATE / MODIFY
        # -------------------------------------------------

        path = self.path_resolver.resolve(
            file_id=record.file_id,
            parent_id=record.parent_id,
            filename=record.filename,
        )

        if path is None:
            return []

        if not self._is_in_scope(path):
            return []

        change = normalize(
            record,
            path,
        )

        if change is None:
            return []

        is_directory = self._is_directory(record)

        # Update our state.
        self.state_store.upsert_file(
            file_id=record.file_id,
            parent_id=record.parent_id,
            name=record.filename,
            path=path,
            is_directory=is_directory,
            last_usn=record.usn,
        )

        return [change]

    def _cascade_directory_rename(
        self,
        dir_file_id: int,
        old_path: str,
        new_path: str,
    ) -> list[FileChange]:
        """Update all descendant paths after a
        directory rename and emit INDEX events
        for affected children.
        """
        # Bulk SQL update of descendant paths.
        self.state_store.update_descendant_paths(
            old_prefix=old_path,
            new_prefix=new_path,
        )

        # Collect INDEX events for direct children
        # (and recurse into subdirectories).
        changes: list[FileChange] = []

        self._collect_descendant_changes(
            dir_file_id,
            changes,
        )

        logger.info(
            "Directory rename cascade: "
            "%s -> %s (%d descendants)",
            old_path,
            new_path,
            len(changes),
        )

        return changes

    def _collect_descendant_changes(
        self,
        parent_id: int,
        changes: list[FileChange],
    ):
        """Recursively collect INDEX events for all
        descendants of a renamed directory.
        """
        children = self.state_store.get_children(
            parent_id
        )

        for child in children:

            changes.append(
                FileChange(
                    action=Action.INDEX,
                    file_id=child.file_id,
                    path=child.path,
                    name=child.name,
                    parent_id=child.parent_id,
                )
            )

            if child.is_directory:
                self._collect_descendant_changes(
                    child.file_id,
                    changes,
                )