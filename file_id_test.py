import ctypes
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

GENERIC_READ = 0x80000000

FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004

OPEN_EXISTING = 3

FILE_ID_TYPE_FILE_ID = 0


class FILE_ID_DESCRIPTOR(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("FileId", ctypes.c_int64),
    ]


CreateFileW = kernel32.CreateFileW
CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
CreateFileW.restype = wintypes.HANDLE


GetFileInformationByHandle = kernel32.GetFileInformationByHandle


class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("FileAttributes", wintypes.DWORD),
        ("CreationTime", ctypes.c_uint64),
        ("LastAccessTime", ctypes.c_uint64),
        ("LastWriteTime", ctypes.c_uint64),
        ("VolumeSerialNumber", wintypes.DWORD),
        ("FileSizeHigh", wintypes.DWORD),
        ("FileSizeLow", wintypes.DWORD),
        ("NumberOfLinks", wintypes.DWORD),
        ("FileIndexHigh", wintypes.DWORD),
        ("FileIndexLow", wintypes.DWORD),
    ]


GetFinalPathNameByHandleW = kernel32.GetFinalPathNameByHandleW
GetFinalPathNameByHandleW.argtypes = [
    wintypes.HANDLE,
    wintypes.LPWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
]
GetFinalPathNameByHandleW.restype = wintypes.DWORD

OpenFileById = kernel32.OpenFileById
OpenFileById.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(FILE_ID_DESCRIPTOR),
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
]
OpenFileById.restype = wintypes.HANDLE

CloseHandle = kernel32.CloseHandle


# ------------------------------------------------------------
# Open a known file
# ------------------------------------------------------------

path = r"C:\Users\Dhanush\BigOneCreateTest.txt"

handle = CreateFileW(
    path,
    GENERIC_READ,
    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
    None,
    OPEN_EXISTING,
    0,
    None,
)

if handle == wintypes.HANDLE(-1).value:
    raise ctypes.WinError(ctypes.get_last_error())

print("Opened:", path)


# ------------------------------------------------------------
# Get its File ID
# ------------------------------------------------------------

info = BY_HANDLE_FILE_INFORMATION()

if not GetFileInformationByHandle(
    handle,
    ctypes.byref(info)
):
    raise ctypes.WinError(ctypes.get_last_error())

file_id = (
    ctypes.c_uint64(info.FileIndexHigh).value << 32
) | ctypes.c_uint64(info.FileIndexLow).value

print(f"File ID: 0x{file_id:016X}")

CloseHandle(handle)


# ------------------------------------------------------------
# Open the SAME file using only its File ID
# ------------------------------------------------------------

volume = CreateFileW(
    r"\\.\C:",
    0,
    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
    None,
    OPEN_EXISTING,
    0,
    None,
)

if volume == wintypes.HANDLE(-1).value:
    raise ctypes.WinError(ctypes.get_last_error())


descriptor = FILE_ID_DESCRIPTOR()

descriptor.dwSize = ctypes.sizeof(FILE_ID_DESCRIPTOR)
descriptor.Type = FILE_ID_TYPE_FILE_ID
descriptor.FileId = ctypes.c_int64(file_id)


file_handle = OpenFileById(
    volume,
    ctypes.byref(descriptor),
    GENERIC_READ,
    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
    None,
    0,
)

if file_handle == wintypes.HANDLE(-1).value:
    error = ctypes.get_last_error()
    CloseHandle(volume)
    raise ctypes.WinError(error)


# ------------------------------------------------------------
# Resolve handle → full path
# ------------------------------------------------------------

buffer = ctypes.create_unicode_buffer(1024)

length = GetFinalPathNameByHandleW(
    file_handle,
    buffer,
    len(buffer),
    0,
)

if length == 0:
    raise ctypes.WinError(ctypes.get_last_error())

print("Resolved path:", buffer.value)


CloseHandle(file_handle)
CloseHandle(volume)

print("Done")