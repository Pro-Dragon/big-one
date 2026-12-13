import ctypes
import struct
from ctypes import wintypes
import win32pipe
import win32file
import win32security

PIPE_NAME = r"\\.\pipe\bigone_test"
VOLUME = r"\\.\C:"

FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_READ_USN_JOURNAL = 0x000900BB

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3


# ==================================================
# Windows API
# ==================================================

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]

kernel32.CreateFileW.restype = wintypes.HANDLE

kernel32.DeviceIoControl.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
    wintypes.LPVOID,
]

kernel32.DeviceIoControl.restype = wintypes.BOOL


# ==================================================
# Structures
# ==================================================

class USN_JOURNAL_DATA(ctypes.Structure):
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


class READ_USN_JOURNAL_DATA(ctypes.Structure):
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


# ==================================================
# Create Named Pipe
# ==================================================

sd = win32security.SECURITY_DESCRIPTOR()
sd.Initialize()

dacl = win32security.ACL()

user_sid = win32security.CreateWellKnownSid(
    win32security.WinAuthenticatedUserSid,
    None
)

dacl.AddAccessAllowedAce(
    win32security.ACL_REVISION,
    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
    user_sid
)

sd.SetSecurityDescriptorDacl(1, dacl, 0)

sa = win32security.SECURITY_ATTRIBUTES()
sa.SECURITY_DESCRIPTOR = sd


pipe = win32pipe.CreateNamedPipe(
    PIPE_NAME,
    win32pipe.PIPE_ACCESS_DUPLEX,
    win32pipe.PIPE_TYPE_MESSAGE
    | win32pipe.PIPE_READMODE_MESSAGE
    | win32pipe.PIPE_WAIT,
    1,
    4096,
    4096,
    0,
    sa
)

print("Server started.")
print("Waiting for client...")

win32pipe.ConnectNamedPipe(pipe, None)

print("Client connected!")


# ==================================================
# Open C:
# ==================================================

volume = kernel32.CreateFileW(
    VOLUME,
    GENERIC_READ,
    FILE_SHARE_READ | FILE_SHARE_WRITE,
    None,
    OPEN_EXISTING,
    0,
    None
)

if volume == wintypes.HANDLE(-1).value:
    raise ctypes.WinError(ctypes.get_last_error())

print("C: volume opened.")


# ==================================================
# Query USN Journal
# ==================================================

journal = USN_JOURNAL_DATA()
returned = wintypes.DWORD()

success = kernel32.DeviceIoControl(
    volume,
    FSCTL_QUERY_USN_JOURNAL,
    None,
    0,
    ctypes.byref(journal),
    ctypes.sizeof(journal),
    ctypes.byref(returned),
    None
)

if not success:
    raise ctypes.WinError(ctypes.get_last_error())

print("USN Journal opened.")
print("Supported versions:",
      journal.MinSupportedMajorVersion,
      "to",
      journal.MaxSupportedMajorVersion)

print("First USN:", journal.FirstUsn)
print("Next USN:", journal.NextUsn)


# ==================================================
# Read USN Journal
# ==================================================

read_data = READ_USN_JOURNAL_DATA()

read_data.StartUsn = journal.FirstUsn
read_data.ReasonMask = 0xFFFFFFFF
read_data.ReturnOnlyOnClose = 0
read_data.Timeout = 0
read_data.BytesToWaitFor = 0
read_data.UsnJournalID = journal.UsnJournalID

read_data.MinMajorVersion = 2
read_data.MaxMajorVersion = 3

buffer = ctypes.create_string_buffer(65536)
bytes_returned = wintypes.DWORD()

success = kernel32.DeviceIoControl(
    volume,
    FSCTL_READ_USN_JOURNAL,
    ctypes.byref(read_data),
    ctypes.sizeof(read_data),
    buffer,
    len(buffer),
    ctypes.byref(bytes_returned),
    None
)

if not success:
    raise ctypes.WinError(ctypes.get_last_error())

print("Bytes returned:", bytes_returned.value)


# ==================================================
# Parse first record
# ==================================================

if bytes_returned.value <= 8:

    message = "No USN records returned."

else:

    # First 8 bytes contain the next USN
    next_usn = struct.unpack_from(
        "<q",
        buffer.raw,
        0
    )[0]

    offset = 8

    record_length = struct.unpack_from(
        "<I",
        buffer.raw,
        offset
    )[0]

    major_version = struct.unpack_from(
        "<H",
        buffer.raw,
        offset + 4
    )[0]

    minor_version = struct.unpack_from(
        "<H",
        buffer.raw,
        offset + 6
    )[0]

    print("Record length:", record_length)
    print("Record version:", major_version, minor_version)

    # --------------------------------------------------
    # Common fields
    #
    # V2:
    # FileReferenceNumber @ 8
    # ParentFileReferenceNumber @ 16
    # USN @ 24
    # Reason @ 40
    # FileNameLength @ 56
    # FileNameOffset @ 58
    #
    # V3 uses the same logical ordering but
    # 128-bit file references.
    # --------------------------------------------------

    if major_version == 2:

        file_reference = struct.unpack_from(
            "<Q",
            buffer.raw,
            offset + 8
        )[0]

        parent_reference = struct.unpack_from(
            "<Q",
            buffer.raw,
            offset + 16
        )[0]

        usn = struct.unpack_from(
            "<q",
            buffer.raw,
            offset + 24
        )[0]

        reason = struct.unpack_from(
            "<I",
            buffer.raw,
            offset + 40
        )[0]

    elif major_version == 3:

        # V3 uses 128-bit file references.
        file_reference = int.from_bytes(
            buffer.raw[offset + 8: offset + 24],
            "little"
        )

        parent_reference = int.from_bytes(
            buffer.raw[offset + 24: offset + 40],
            "little"
        )

        usn = struct.unpack_from(
            "<q",
            buffer.raw,
            offset + 40
        )[0]

        reason = struct.unpack_from(
            "<I",
            buffer.raw,
            offset + 56
        )[0]

    else:

        message = (
            f"Unsupported USN record version: "
            f"{major_version}.{minor_version}"
        )

        win32file.WriteFile(
            pipe,
            message.encode()
        )

        kernel32.CloseHandle(volume)
        win32file.CloseHandle(pipe)
        raise SystemExit


    # --------------------------------------------------
    # Filename fields
    # --------------------------------------------------

    if major_version == 2:

        filename_length = struct.unpack_from(
            "<H",
            buffer.raw,
            offset + 56
        )[0]

        filename_offset = struct.unpack_from(
            "<H",
            buffer.raw,
            offset + 58
        )[0]

    else:

        filename_length = struct.unpack_from(
            "<H",
            buffer.raw,
            offset + 72
        )[0]

        filename_offset = struct.unpack_from(
            "<H",
            buffer.raw,
            offset + 74
        )[0]


    filename_start = offset + filename_offset
    filename_end = filename_start + filename_length

    filename = buffer.raw[
        filename_start:filename_end
    ].decode("utf-16le", errors="replace")


    message = (
        f"USN EVENT\n"
        f"Record Version: {major_version}.{minor_version}\n"
        f"Record Length: {record_length}\n"
        f"File ID: {file_reference}\n"
        f"Parent ID: {parent_reference}\n"
        f"USN: {usn}\n"
        f"Reason: 0x{reason:08X}\n"
        f"Filename: {filename}\n"
        f"Next USN: {next_usn}\n"
    )


# ==================================================
# Send to normal process
# ==================================================

win32file.WriteFile(
    pipe,
    message.encode()
)

print("USN event sent.")

kernel32.CloseHandle(volume)
win32file.CloseHandle(pipe)

print("Server finished.")