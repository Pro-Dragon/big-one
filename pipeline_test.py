from normalizer import normalize
from change_manager import ChangeManager


manager = ChangeManager()

events = [
    ("Test.txt", ["FILE_CREATE"]),
    ("Test.txt", ["DATA_EXTEND", "CLOSE"]),
    ("Test.txt", ["DATA_EXTEND", "CLOSE"]),
]

for path, reasons in events:

    event = normalize(reasons)

    if event:
        manager.add(path, event)


print(manager.flush())
