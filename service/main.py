import logging
import time

import win32service
import win32serviceutil
import servicemanager

from service.bootstrap import build_initial_state
from service.config import STATE_DB, VOLUME
from service.deduplicator import Deduplicator
from service.pipe_server import PipeServer
from service.state_store import StateStore
from service.usn_reader import USNReader
from service.change_processor import ChangeProcessor


logger = logging.getLogger("BigOneService")


class BigOneService(
    win32serviceutil.ServiceFramework
):

    _svc_name_ = "BigOneService"
    _svc_display_name_ = "Big-one File Change Service"
    _svc_description_ = (
        "Provides NTFS USN filesystem "
        "changes to Big-one."
    )

    def __init__(
        self,
        args,
    ):
        super().__init__(args)

        self.stop_event = False

        self.reader = None
        self.state_store = None
        self.pipe_server = None

    def SvcStop(self):

        self.ReportServiceStatus(
            win32service.SERVICE_STOP_PENDING
        )

        self.stop_event = True

    def SvcDoRun(self):

        servicemanager.LogInfoMsg(
            "BigOneService started."
        )

        try:
            self.run()

        except Exception as exc:

            servicemanager.LogErrorMsg(
                f"BigOneService failed: {exc}"
            )

            raise

    def run(self):

        self.state_store = StateStore(
            STATE_DB
        )

        self.reader = USNReader(
            VOLUME
        )

        self.reader.open()

        journal = self.reader.query_journal()

        journal_id = journal.UsnJournalID
        first_usn = journal.FirstUsn
        next_usn = journal.NextUsn

        logger.info(
            "Journal ID: %d, "
            "First USN: %d, "
            "Next USN: %d",
            journal_id,
            first_usn,
            next_usn,
        )

        checkpoint = (
            self.state_store
            .get_checkpoint(VOLUME)
        )

        needs_full_scan = False

        if checkpoint is None:

            logger.info(
                "No checkpoint found. "
                "Full initial scan required."
            )
            needs_full_scan = True

        elif checkpoint["journal_id"] != journal_id:

            logger.info(
                "Journal ID changed "
                "(was %d, now %d). "
                "Full state rebuild required.",
                checkpoint["journal_id"],
                journal_id,
            )
            needs_full_scan = True

        elif checkpoint["last_usn"] < first_usn:

            logger.info(
                "Checkpoint USN %d is before "
                "journal first USN %d. "
                "Journal rollover detected. "
                "Full state rebuild required.",
                checkpoint["last_usn"],
                first_usn,
            )
            needs_full_scan = True

        if needs_full_scan:

            self.state_store.clear_all_state()
            build_initial_state(self.state_store)

            # Start from current journal position.
            start_usn = next_usn

            # Save initial checkpoint.
            self.state_store.save_checkpoint(
                volume=VOLUME,
                journal_id=journal_id,
                last_usn=next_usn,
            )

            logger.info(
                "Initial state built. "
                "Tracking %d entries. "
                "Starting from USN %d.",
                self.state_store.count_files(),
                start_usn,
            )

        else:

            start_usn = checkpoint["last_usn"]

            logger.info(
                "Resuming from checkpoint "
                "USN %d.",
                start_usn,
            )

        processor = ChangeProcessor(
            self.state_store
        )

        deduplicator = Deduplicator()

        self.pipe_server = PipeServer()

        self.pipe_server.create()

        self._wait_for_client()

        while not self.stop_event:

            try:

                result = self.reader.read(
                    start_usn
                )

            except Exception as exc:

                logger.error(
                    "USN read failed: %s",
                    exc,
                )
                time.sleep(1)
                continue

            records, new_usn = result

            changes = []

            for record in records:

                record_changes = (
                    processor.process_record(
                        record
                    )
                )

                changes.extend(record_changes)

            changes = deduplicator.process(
                changes
            )

            if changes:

                success = self.pipe_server.send(
                    changes
                )

                if not success:

                    logger.warning(
                        "Pipe broken. "
                        "Waiting for reconnect."
                    )

                    self._reconnect_client()

                    # Retry sending.
                    self.pipe_server.send(changes)

            if new_usn > start_usn:

                self.state_store.save_checkpoint(
                    volume=VOLUME,
                    journal_id=journal_id,
                    last_usn=new_usn,
                )

                start_usn = new_usn

            else:

                time.sleep(0.5)

        self.shutdown()

    def _wait_for_client(self):
        """Wait for the Big-one application to
        connect to the named pipe."""
        logger.info(
            "Waiting for Big-one application "
            "to connect..."
        )

        self.pipe_server.wait_for_client()

        logger.info(
            "Big-one application connected."
        )

    def _reconnect_client(self):
        """Handle pipe client disconnect and wait
        for reconnection."""
        self.pipe_server.disconnect_client()
        self.pipe_server.wait_for_client()

        logger.info(
            "Big-one application reconnected."
        )

    def shutdown(self):

        logger.info(
            "BigOneService shutting down."
        )

        if self.pipe_server:
            self.pipe_server.close()

        if self.reader:
            self.reader.close()

        if self.state_store:
            self.state_store.close()

        servicemanager.LogInfoMsg(
            "BigOneService stopped."
        )


if __name__ == "__main__":
    win32serviceutil.HandleCommandLine(
        BigOneService
    )