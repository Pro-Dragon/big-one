import ctypes
from ctypes import wintypes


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
# ============================================================
# Constants
# ============================================================

GENERIC_READ = 0x80000000

FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004

SHARE = (
    FILE_SHARE_READ
    | FILE_SHARE_WRITE
    | FILE_SHARE_DELETE
)

OPEN_EXISTING = 3

FSCTL_QUERY_USN_JOURNAL = 0x000900F4
FSCTL_READ_USN_JOURNAL = 0x000900BB

USN_REASON_ALL = 0x80FFFFFF


# ============================================================
# Journal information
# ============================================================

class Journal(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint64),
        ("first", ctypes.c_int64),
        ("next", ctypes.c_int64),
        ("lowest", ctypes.c_int64),
        ("max", ctypes.c_int64),
        ("size", ctypes.c_uint64),
        ("delta", ctypes.c_uint64),
        ("min_version", ctypes.c_uint16),
        ("max_version", ctypes.c_uint16),
    ]


# ============================================================
# READ_USN_JOURNAL_DATA_V1
# ============================================================

class ReadJournal(ctypes.Structure):
    _fields_ = [
        ("start", ctypes.c_int64),
        ("reason", ctypes.c_uint32),
        ("close", ctypes.c_uint32),
        ("timeout", ctypes.c_uint64),
        ("bytes", ctypes.c_uint64),
        ("journal_id", ctypes.c_uint64),
        ("min_version", ctypes.c_uint16),
        ("max_version", ctypes.c_uint16),
    ]


# ============================================================
# USN Record V3
# ============================================================

class USNRecordV3(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("major", ctypes.c_uint16),
        ("minor", ctypes.c_uint16),
        ("file_ref", ctypes.c_ubyte * 16),
        ("parent_ref", ctypes.c_ubyte * 16),
        ("usn", ctypes.c_int64),
        ("timestamp", ctypes.c_int64),
        ("reason", ctypes.c_uint32),
        ("source", ctypes.c_uint32),
        ("security", ctypes.c_uint32),
        ("attributes", ctypes.c_uint32),
        ("name_length", ctypes.c_uint16),
        ("name_offset", ctypes.c_uint16),
    ]


# ============================================================
# Open C:
# ============================================================

print("Opening C: ...")

handle = kernel32.CreateFileW(
    r"\\.\C:",
    GENERIC_READ,
    SHARE,
    None,
    OPEN_EXISTING,
    0,
    None,
)

if handle == wintypes.HANDLE(-1).value:
    raise ctypes.WinError(ctypes.get_last_error())

print("C: opened successfully")


try:

    # ========================================================
    # Query USN Journal
    # ========================================================

    print("\nQuerying USN Journal...")

    journal = Journal()
    returned = wintypes.DWORD()

    ok = kernel32.DeviceIoControl(
        handle,
        FSCTL_QUERY_USN_JOURNAL,
        None,
        0,
        ctypes.byref(journal),
        ctypes.sizeof(journal),
        ctypes.byref(returned),
        None,
    )

    if not ok:
        error = ctypes.get_last_error()
        print(f"Query failed. Error: {error}")
        raise ctypes.WinError(error)

    print("Query succeeded!")

    print(f"Journal ID:    0x{journal.id:016x}")
    print(f"First USN:     0x{journal.first:016x}")
    print(f"Next USN:      0x{journal.next:016x}")
    print(f"Lowest USN:    0x{journal.lowest:016x}")
    print(f"Max size:      {journal.max}")
    print(f"Allocation:    {journal.size}")
    print(f"Delta:         {journal.delta}")
    print(f"Min version:   {journal.min_version}")
    print(f"Max version:   {journal.max_version}")


    # ========================================================
    # Save checkpoint
    # ========================================================

    checkpoint = journal.next

    print(f"\nCheckpoint: 0x{checkpoint:016x}")


    # ========================================================
    # Wait for filesystem changes
    # ========================================================

    input(
        "\nMake a file change somewhere on C:, "
        "then press ENTER..."
    )


    # ========================================================
    # Prepare read request
    # ========================================================

    print("\nPreparing journal read...")

    request = ReadJournal(
        checkpoint,
        USN_REASON_ALL,
        0,
        0,
        0,
        journal.id,
        2,
        4,
    )


    # ========================================================
    # Read USN Journal
    # ========================================================

    print("Reading USN Journal...")

    buffer = ctypes.create_string_buffer(
        1024 * 1024
    )

    returned = wintypes.DWORD()

    ok = kernel32.DeviceIoControl(
        handle,
        FSCTL_READ_USN_JOURNAL,
        ctypes.byref(request),
        ctypes.sizeof(request),
        buffer,
        len(buffer),
        ctypes.byref(returned),
        None,
    )

    if not ok:
        error = ctypes.get_last_error()

        print(f"Read failed. Error: {error}")

        raise ctypes.WinError(error)

    print("Read succeeded!")

    print(f"Bytes returned: {returned.value}")


    # ========================================================
    # Parse records
    # ========================================================

    print("\nUSN Records:")

    offset = 8

    count = 0

    while offset + 8 <= returned.value:

        address = (
            ctypes.addressof(buffer)
            + offset
        )

        record = USNRecordV3.from_address(address)

        if record.length == 0:
            break

        name = ctypes.string_at(
            address + record.name_offset,
            record.name_length
        ).decode(
            "utf-16le",
            errors="replace"
        )

        print(
            f"USN=0x{record.usn:016x} | "
            f"Version={record.major}.{record.minor} | "
            f"Reason=0x{record.reason:08x} | "
            f"File={name}"
        )

        count += 1

        offset += record.length


    print(f"\nTotal records: {count}")


finally:

    kernel32.CloseHandle(handle)

    print("\nVolume handle closed.")


print("Done.")