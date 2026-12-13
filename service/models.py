from dataclasses import dataclass
from enum import Enum


class Action(str, Enum):
    INDEX = "INDEX"
    DELETE = "DELETE"


@dataclass
class FileState:
    file_id: int
    parent_id: int | None
    name: str
    path: str
    is_directory: bool
    last_usn: int = 0


@dataclass
class FileChange:
    action: Action
    file_id: int
    path: str
    name: str = ""
    parent_id: int | None = None