FILE_CREATE = 0x00000100
FILE_DELETE = 0x00000200

DATA_OVERWRITE = 0x00000001
DATA_EXTEND = 0x00000002
DATA_TRUNCATION = 0x00000004

RENAME_OLD_NAME = 0x00001000
RENAME_NEW_NAME = 0x00002000

BASIC_INFO_CHANGE = 0x00008000

CLOSE = 0x80000000


REASONS = {
    DATA_OVERWRITE: "DATA_OVERWRITE",
    DATA_EXTEND: "DATA_EXTEND",
    DATA_TRUNCATION: "DATA_TRUNCATION",
    FILE_CREATE: "FILE_CREATE",
    FILE_DELETE: "FILE_DELETE",
    RENAME_OLD_NAME: "RENAME_OLD_NAME",
    RENAME_NEW_NAME: "RENAME_NEW_NAME",
    BASIC_INFO_CHANGE: "BASIC_INFO_CHANGE",
    CLOSE: "CLOSE",
}


def decode_reason(reason):
    result = []

    for flag, name in REASONS.items():
        if reason & flag:
            result.append(name)

    return result


# Test
tests = [
    0x00000100,
    0x00000102,
    
    0x80000102,
    0x00001000,
    0x00002000,
]

for reason in tests:
    print(f"0x{reason:08X} -> {decode_reason(reason)}")