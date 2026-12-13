from service.models import Action, FileChange


class Deduplicator:

    def process(
        self,
        changes: list[FileChange],
    ) -> list[FileChange]:

        final: dict[int, FileChange] = {}

        for change in changes:

            existing = final.get(
                change.file_id
            )

            if existing is None:
                final[change.file_id] = change
                continue

            # DELETE wins if it is the final
            # operation seen for the file.
            if change.action == Action.DELETE:
                final[change.file_id] = change

            elif change.action == Action.INDEX:
                final[change.file_id] = change

        return list(final.values())