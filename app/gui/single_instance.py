from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Callable

from PySide6.QtNetwork import QLocalServer, QLocalSocket


def single_instance_server_name(db_path: str | Path) -> str:
    raw = os.path.normcase(os.path.normpath(os.path.abspath(str(db_path))))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"BigOneGui-{digest}"


class SingleInstanceGuard:
    """Focuses an already-running GUI window instead of opening a second copy."""

    def __init__(self, server_name: str, on_activate: Callable[[], None]):
        self.server_name = server_name
        self._on_activate = on_activate
        self._server: QLocalServer | None = None

    def try_notify_existing(self, *, timeout_ms: int = 250) -> bool:
        sock = QLocalSocket()
        sock.connectToServer(self.server_name)
        if not sock.waitForConnected(timeout_ms):
            return False
        sock.write(b"SHOW\n")
        sock.flush()
        sock.waitForBytesWritten(timeout_ms)
        sock.disconnectFromServer()
        return True

    def start_listening(self) -> bool:
        QLocalServer.removeServer(self.server_name)
        server = QLocalServer()
        server.newConnection.connect(self._handle_connection)
        if not server.listen(self.server_name):
            return False
        self._server = server
        return True

    def _handle_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                continue
            sock.waitForReadyRead(100)
            sock.close()
            self._on_activate()

    def close(self) -> None:
        if self._server is not None:
            self._server.close()
            QLocalServer.removeServer(self.server_name)
            self._server = None

