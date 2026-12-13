from dataclasses import dataclass


@dataclass
class PendingRename:
    file_id: int
    parent_id: int
    old_name: str


class RenameTracker:

    def __init__(self):
        self.pending: dict[int, PendingRename] = {}

    def old_name(
        self,
        file_id: int,
        parent_id: int,
        name: str,
    ):
        self.pending[file_id] = PendingRename(
            file_id=file_id,
            parent_id=parent_id,
            old_name=name,
        )

    def new_name(
        self,
        file_id: int,
    ) -> PendingRename | None:

        return self.pending.pop(
            file_id,
            None,
        )

    def remove(self, file_id: int):
        self.pending.pop(file_id, None)