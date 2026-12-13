import json

import win32file

from service.normalizer import FileChange
from service.pipe_server import PIPE_NAME


class PipeClient:
    def __init__(self):
        self.pipe = None

    def connect(self):
        self.pipe = win32file.CreateFile(
            PIPE_NAME,
            win32file.GENERIC_READ,
            0,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )

    def receive(self) -> FileChange:
        _, data = win32file.ReadFile(
            self.pipe,
            64 * 1024,
        )

        message = json.loads(data.decode("utf-8"))

        return FileChange(
            action=message["action"],
            file_id=message["file_id"],
            path=message["path"],
            name=message.get("name", ""),
            parent_id=message.get("parent_id"),
        )

    def close(self):
        if self.pipe is not None:
            win32file.CloseHandle(self.pipe)
            self.pipe = None