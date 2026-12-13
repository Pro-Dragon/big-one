from pathlib import Path


VOLUME = r"\\.\C:"
ROOT_PATH = Path(r"C:\Users")

# Normalized uppercase for fast prefix comparison.
ROOT_PATH_STR = str(ROOT_PATH).upper()

PIPE_NAME = r"\\.\pipe\BigOneChanges"

# Development:
STATE_DB = Path(r"C:\BigOneTest\state.db")

# Later in production use:
# STATE_DB = Path(r"C:\ProgramData\BigOne\state.db")

USN_READ_BUFFER_SIZE = 1024 * 1024

# NTFS file attribute flag for directories.
FILE_ATTRIBUTE_DIRECTORY = 0x10

# Bootstrap batch size for SQLite commits.
BOOTSTRAP_BATCH_SIZE = 500