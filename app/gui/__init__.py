"""Big-one lightweight PySide6 desktop GUI client.

This package communicates strictly with the Big-one daemon process over a
local Windows Named Pipe (``app.monitoring.control_pipe``). It must never
import ``torch``, ``sentence_transformers``, ``lancedb``, ``sqlite3``, or
``app.core.index_manager``.
"""

from __future__ import annotations

__all__ = ["__version__"]
__version__ = "1.0.0"

