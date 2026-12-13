import os


def open_in_explorer(path: str):
    os.startfile(os.path.abspath(path))
