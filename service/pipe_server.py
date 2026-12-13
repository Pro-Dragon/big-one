import json
import logging

import pywintypes
import win32file
import win32pipe
import win32security

from service.config import PIPE_NAME
from service.models import FileChange


logger = logging.getLogger("BigOneService")


class PipeServer:

    def __init__(self):
        self.pipe = None

    def _security_attributes(self):

        sd = win32security.SECURITY_DESCRIPTOR()
        sd.Initialize()

        dacl = win32security.ACL()

        sid = win32security.CreateWellKnownSid(
            win32security.WinAuthenticatedUserSid,
            None,
        )

        dacl.AddAccessAllowedAce(
            win32security.ACL_REVISION,
            win32file.GENERIC_READ
            | win32file.GENERIC_WRITE,
            sid,
        )

        sd.SetSecurityDescriptorDacl(
            1,
            dacl,
            0,
        )

        sa = win32security.SECURITY_ATTRIBUTES()
        sa.SECURITY_DESCRIPTOR = sd

        return sa

    def create(self):

        self.pipe = win32pipe.CreateNamedPipe(
            PIPE_NAME,

            win32pipe.PIPE_ACCESS_OUTBOUND,

            win32pipe.PIPE_TYPE_MESSAGE
            | win32pipe.PIPE_READMODE_MESSAGE
            | win32pipe.PIPE_WAIT,

            1,

            64 * 1024,

            64 * 1024,

            0,

            self._security_attributes(),
        )

        logger.info(
            "Named pipe created: %s",
            PIPE_NAME,
        )

    def wait_for_client(self):

        logger.info("Waiting for client...")

        win32pipe.ConnectNamedPipe(
            self.pipe,
            None,
        )

        logger.info("Client connected.")

    def disconnect_client(self):
        """Disconnect the current client so a new
        one can connect."""
        if self.pipe is not None:
            try:
                win32pipe.DisconnectNamedPipe(
                    self.pipe
                )
            except pywintypes.error:
                pass

    def send(
        self,
        changes: list[FileChange],
    ) -> bool:
        """Send changes to the connected client.

        Returns True if all were sent successfully.
        Returns False if the pipe is broken.
        """
        for change in changes:

            message = {
                "version": 1,
                "action": change.action.value,
                "file_id": str(change.file_id),
                "name": change.name,
                "path": change.path,
                "parent_id": str(change.parent_id) if change.parent_id else None,
            }

            data = (
                json.dumps(message)
                + "\n"
            ).encode("utf-8")

            try:
                win32file.WriteFile(
                    self.pipe,
                    data,
                )
            except pywintypes.error as exc:
                logger.warning(
                    "Pipe write failed: %s",
                    exc,
                )
                return False

        return True

    def close(self):

        if self.pipe is not None:
            try:
                win32file.CloseHandle(
                    self.pipe
                )
            except pywintypes.error:
                pass

            self.pipe = None