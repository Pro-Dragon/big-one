import ctypes
import struct
from ctypes import wintypes
from dataclasses import dataclass


FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_READ_USN_JOURNAL = 0x000900BB

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3


@dataclass
class USNRecord:
    record_length: int
    major_version: int
    minor_version: int
    file_id: int
    parent_id: int
    usn: int
    reason: int
    file_attributes: int
    filename: str


class USNReader:
    def __init__(self, volume: str = r"\\.\C:"):
        self.volume_path = volume
        self.handle = None
        self.journal = None

        self.kernel32 = ctypes.WinDLL(
            "kernel32",
            use_last_error=True
        )

        self._configure_api()

    def _configure_api(self):
        self.kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]

        self.kernel32.CreateFileW.restype = wintypes.HANDLE

        self.kernel32.DeviceIoControl.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]

        self.kernel32.DeviceIoControl.restype = wintypes.BOOL

    def open(self):
        self.handle = self.kernel32.CreateFileW(
            self.volume_path,
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )

        if self.handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(
                ctypes.get_last_error()
            )

    def close(self):
        if self.handle is not None:
            self.kernel32.CloseHandle(self.handle)
            self.handle = None

    def query_journal(self):
        class USNJournalData(ctypes.Structure):
            _fields_ = [
                ("UsnJournalID", ctypes.c_ulonglong),
                ("FirstUsn", ctypes.c_longlong),
                ("NextUsn", ctypes.c_longlong),
                ("LowestValidUsn", ctypes.c_longlong),
                ("MaxUsn", ctypes.c_longlong),
                ("MaximumSize", ctypes.c_ulonglong),
                ("AllocationDelta", ctypes.c_ulonglong),
                ("MinSupportedMajorVersion", ctypes.c_ushort),
                ("MaxSupportedMajorVersion", ctypes.c_ushort),
                ("Flags", ctypes.c_ulong),
                ("RangeTrackChunkSize", ctypes.c_ulonglong),
                ("RangeTrackFileSizeThreshold", ctypes.c_longlong),
            ]

        journal = USNJournalData()
        returned = wintypes.DWORD()

        success = self.kernel32.DeviceIoControl(
            self.handle,
            FSCTL_QUERY_USN_JOURNAL,
            None,
            0,
            ctypes.byref(journal),
            ctypes.sizeof(journal),
            ctypes.byref(returned),
            None,
        )

        if not success:
            raise ctypes.WinError(
                ctypes.get_last_error()
            )

        self.journal = journal

        return journal

    def read(self, start_usn: int):
        class ReadUSNJournalData(ctypes.Structure):
            _fields_ = [
                ("StartUsn", ctypes.c_longlong),
                ("ReasonMask", ctypes.c_ulong),
                ("ReturnOnlyOnClose", ctypes.c_ulong),
                ("Timeout", ctypes.c_ulonglong),
                ("BytesToWaitFor", ctypes.c_ulonglong),
                ("UsnJournalID", ctypes.c_ulonglong),
                ("MinMajorVersion", ctypes.c_ushort),
                ("MaxMajorVersion", ctypes.c_ushort),
            ]

        request = ReadUSNJournalData()

        request.StartUsn = start_usn
        request.ReasonMask = 0xFFFFFFFF
        request.ReturnOnlyOnClose = 0
        request.Timeout = 0
        request.BytesToWaitFor = 0
        request.UsnJournalID = self.journal.UsnJournalID

        request.MinMajorVersion = 2
        request.MaxMajorVersion = 3

        buffer = ctypes.create_string_buffer(65536)
        bytes_returned = wintypes.DWORD()

        success = self.kernel32.DeviceIoControl(
            self.handle,
            FSCTL_READ_USN_JOURNAL,
            ctypes.byref(request),
            ctypes.sizeof(request),
            buffer,
            len(buffer),
            ctypes.byref(bytes_returned),
            None,
        )

        if not success:
            raise ctypes.WinError(
                ctypes.get_last_error()
            )

        return self._parse_records(
            buffer.raw,
            bytes_returned.value,
        )

    def _parse_records(self, data: bytes, size: int):
        if size < 8:
            return [], 0

        next_usn = struct.unpack_from(
            "<q",
            data,
            0,
        )[0]

        if size == 8:
            return [], next_usn

        records = []

        offset = 8

        while offset + 8 <= size:

            record_length = struct.unpack_from(
                "<I",
                data,
                offset,
            )[0]

            if record_length == 0:
                break

            if offset + record_length > size:
                break

            major_version = struct.unpack_from(
                "<H",
                data,
                offset + 4,
            )[0]

            minor_version = struct.unpack_from(
                "<H",
                data,
                offset + 6,
            )[0]

            if major_version == 2:
                record = self._parse_v2(
                    data,
                    offset,
                    record_length,
                    major_version,
                    minor_version,
                )

            elif major_version == 3:
                record = self._parse_v3(
                    data,
                    offset,
                    record_length,
                    major_version,
                    minor_version,
                )

            else:
                offset += record_length
                continue

            records.append(record)

            offset += record_length

        return records, next_usn

    def _parse_v2(
        self,
        data,
        offset,
        record_length,
        major_version,
        minor_version,
    ):
        file_id = struct.unpack_from(
            "<Q",
            data,
            offset + 8,
        )[0]

        parent_id = struct.unpack_from(
            "<Q",
            data,
            offset + 16,
        )[0]

        usn = struct.unpack_from(
            "<q",
            data,
            offset + 24,
        )[0]

        reason = struct.unpack_from(
            "<I",
            data,
            offset + 40,
        )[0]

        file_attributes = struct.unpack_from(
            "<I",
            data,
            offset + 52,
        )[0]

        filename_length = struct.unpack_from(
            "<H",
            data,
            offset + 56,
        )[0]

        filename_offset = struct.unpack_from(
            "<H",
            data,
            offset + 58,
        )[0]

        filename = self._decode_filename(
            data,
            offset,
            filename_offset,
            filename_length,
        )

        return USNRecord(
            record_length,
            major_version,
            minor_version,
            file_id,
            parent_id,
            usn,
            reason,
            file_attributes,
            filename,
        )

    def _parse_v3(
        self,
        data,
        offset,
        record_length,
        major_version,
        minor_version,
    ):
        file_id = int.from_bytes(
            data[offset + 8:offset + 24],
            "little",
        )

        parent_id = int.from_bytes(
            data[offset + 24:offset + 40],
            "little",
        )

        usn = struct.unpack_from(
            "<q",
            data,
            offset + 40,
        )[0]

        reason = struct.unpack_from(
            "<I",
            data,
            offset + 56,
        )[0]

        file_attributes = struct.unpack_from(
            "<I",
            data,
            offset + 68,
        )[0]

        filename_length = struct.unpack_from(
            "<H",
            data,
            offset + 72,
        )[0]

        filename_offset = struct.unpack_from(
            "<H",
            data,
            offset + 74,
        )[0]

        filename = self._decode_filename(
            data,
            offset,
            filename_offset,
            filename_length,
        )

        return USNRecord(
            record_length,
            major_version,
            minor_version,
            file_id,
            parent_id,
            usn,
            reason,
            file_attributes,
            filename,
        )

    @staticmethod
    def _decode_filename(
        data,
        offset,
        filename_offset,
        filename_length,
    ):
        start = offset + filename_offset
        end = start + filename_length

        return data[start:end].decode(
            "utf-16le",
            errors="replace",
        )