"""Tests for the normalizer module."""
import pytest

from service.models import Action
from service.normalizer import normalize
from service.usn_decoder import USNReason
from service.usn_reader import USNRecord


def make_record(reason, file_id=123):
    return USNRecord(
        record_length=104,
        major_version=3,
        minor_version=0,
        file_id=file_id,
        parent_id=456,
        usn=789,
        reason=reason,
        file_attributes=0,
        filename="test.txt",
    )


class TestNormalize:

    def test_file_create_returns_index(self):
        record = make_record(
            USNReason.FILE_CREATE
        )
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.INDEX
        assert result.file_id == 123

    def test_data_overwrite_returns_index(self):
        record = make_record(
            USNReason.DATA_OVERWRITE
        )
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.INDEX

    def test_data_extend_returns_index(self):
        record = make_record(
            USNReason.DATA_EXTEND
        )
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.INDEX

    def test_data_truncation_returns_index(self):
        record = make_record(
            USNReason.DATA_TRUNCATION
        )
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.INDEX

    def test_basic_info_change_returns_index(self):
        record = make_record(
            USNReason.BASIC_INFO_CHANGE
        )
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.INDEX

    def test_file_delete_returns_delete(self):
        record = make_record(
            USNReason.FILE_DELETE
        )
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.DELETE

    def test_close_only_returns_none(self):
        record = make_record(USNReason.CLOSE)
        result = normalize(record, r"C:\test.txt")

        assert result is None

    def test_delete_wins_over_index(self):
        """DELETE should take precedence when both
        DELETE and modify flags are set."""
        reason = (
            USNReason.FILE_DELETE
            | USNReason.DATA_OVERWRITE
        )
        record = make_record(reason)
        result = normalize(record, r"C:\test.txt")

        assert result is not None
        assert result.action == Action.DELETE

    def test_none_path_returns_none(self):
        record = make_record(
            USNReason.FILE_CREATE
        )
        result = normalize(record, None)

        assert result is None

    def test_security_change_returns_none(self):
        record = make_record(
            USNReason.SECURITY_CHANGE
        )
        result = normalize(record, r"C:\test.txt")

        assert result is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])