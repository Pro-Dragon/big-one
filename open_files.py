import os
import subprocess


def open_in_explorer(path: str):
    os.startfile(os.path.abspath(path))


def reveal_in_explorer(path: str):
    """Open Windows Explorer with ``path`` selected (handles spaces and commas)."""
    abs_path = os.path.abspath(path).replace('"', "")
    if os.name == "nt":
        # Pass a raw command line so list2cmdline does not quote "/select," itself,
        # which breaks explorer.exe whenever the path contains spaces.
        subprocess.Popen(f'explorer.exe /select,"{abs_path}"')
    else:
        open_in_explorer(os.path.dirname(abs_path) or abs_path)
