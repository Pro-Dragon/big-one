from service.models import Action, FileChange
from service.usn_decoder import USNReason
from service.usn_reader import USNRecord


INDEX_REASONS = (
    USNReason.FILE_CREATE
    | USNReason.DATA_OVERWRITE
    | USNReason.DATA_EXTEND
    | USNReason.DATA_TRUNCATION
    | USNReason.BASIC_INFO_CHANGE
    | USNReason.RENAME_OLD_NAME
    | USNReason.RENAME_NEW_NAME
)


def normalize(
    record: USNRecord,
    path: str | None,
) -> FileChange | None:

    if path is None:
        return None

    reasons = USNReason(record.reason)

    if reasons & USNReason.FILE_DELETE:
        return FileChange(
            action=Action.DELETE,
            file_id=record.file_id,
            path=path,
            name=record.filename,
            parent_id=record.parent_id,
        )

    if reasons & INDEX_REASONS:
        return FileChange(
            action=Action.INDEX,
            file_id=record.file_id,
            path=path,
            name=record.filename,
            parent_id=record.parent_id,
        )

    return None