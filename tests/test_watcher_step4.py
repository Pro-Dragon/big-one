"""Unit and live-filesystem tests for Step 4: BigOneEventHandler and WatchdogWatcher."""

from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from watchdog.events import (
    DirCreatedEvent,
    DirDeletedEvent,
    DirModifiedEvent,
    DirMovedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
)

from app.monitoring.event_handler import BigOneEventHandler
from app.monitoring.event_queue import CoalescingEventQueue
from app.monitoring.events import EventProvider, EventType
from app.monitoring.folder_store import FolderStore
from app.monitoring.path_validator import PathValidator
from app.monitoring.watcher import WatchdogWatcher


class TestBigOneEventHandler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.docs = self.root / "Documents"
        self.work = self.docs / "Work"
        self.backup = self.root / "DocumentsBackup"
        self.appdata = self.root / "AppData"
        self.outside = Path(self.tmp.name) / "outside"
        for d in (self.docs, self.work, self.backup, self.appdata, self.outside):
            d.mkdir(parents=True, exist_ok=True)

        self.validator = PathValidator(root_dir=self.root)
        self.queue = CoalescingEventQueue(debounce_seconds=0.0, validator=self.validator)
        self.handler = BigOneEventHandler(
            event_sink=self.queue,
            validator=self.validator,
            selected_roots=["Documents"],
        )

    def tearDown(self):
        self.queue.close()
        self.tmp.cleanup()

    def _drain(self):
        events = []
        while True:
            ev = self.queue.pop_ready()
            if ev is None:
                break
            events.append(ev)
            self.queue.mark_done(ev)
        return events

    def test_file_events_filtering_and_boundary_checks(self):
        valid_note = self.work / "note.md"
        valid_note.write_text("# Title", encoding="utf-8")
        ignored_ext = self.work / "script.py"
        ignored_ext.write_text("print(1)", encoding="utf-8")
        backup_note = self.backup / "note.md"
        backup_note.write_text("# Backup", encoding="utf-8")
        appdata_note = self.appdata / "note.md"
        appdata_note.write_text("# AppData", encoding="utf-8")

        self.handler.on_created(FileCreatedEvent(str(valid_note)))
        self.handler.on_created(FileCreatedEvent(str(ignored_ext)))
        self.handler.on_created(FileCreatedEvent(str(backup_note)))
        self.handler.on_created(FileCreatedEvent(str(appdata_note)))

        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.FILE_CREATED)
        self.assertEqual(events[0].path, str(valid_note))

        # DirModifiedEvent is ignored; FileModifiedEvent on valid file is queued.
        self.handler.on_modified(DirModifiedEvent(str(self.docs)))
        self.handler.on_modified(FileModifiedEvent(str(valid_note)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.FILE_MODIFIED)

        # Deleting the file queues FILE_DELETED even when file no longer exists on disk.
        valid_note.unlink()
        self.handler.on_deleted(FileDeletedEvent(str(valid_note)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.FILE_DELETED)

    def test_directory_events_and_windows_dir_delete_quirk(self):
        subdir = self.docs / "Projects"
        subdir.mkdir()
        dotted_dir = self.docs / "release.2026"
        dotted_dir.mkdir()

        self.handler.on_created(DirCreatedEvent(str(subdir)))
        self.handler.on_created(DirCreatedEvent(str(dotted_dir)))
        events = self._drain()
        self.assertEqual(
            {(e.event_type, e.path) for e in events},
            {
                (EventType.DIR_CREATED, str(subdir)),
                (EventType.DIR_CREATED, str(dotted_dir)),
            },
        )

        # Simulate Windows ReadDirectoryChangesW emitting FileDeletedEvent for deleted dirs.
        subdir.rmdir()
        dotted_dir.rmdir()
        self.handler.on_deleted(FileDeletedEvent(str(subdir)))
        self.handler.on_deleted(FileDeletedEvent(str(dotted_dir)))
        # Temp unsupported file deletion must still be ignored.
        self.handler.on_deleted(FileDeletedEvent(str(self.docs / "junk.tmp")))

        events = self._drain()
        self.assertEqual(
            {(e.event_type, e.path) for e in events},
            {
                (EventType.DIR_DELETED, str(subdir)),
                (EventType.DIR_DELETED, str(dotted_dir)),
            },
        )

        # Explicit DirDeletedEvent also works.
        self.handler.on_deleted(DirDeletedEvent(str(self.work)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.DIR_DELETED)

    def test_cross_boundary_file_and_directory_moves(self):
        # 1. File move within selected -> FILE_MOVED
        a = self.docs / "a.txt"
        b = self.docs / "b.txt"
        b.write_text("hello", encoding="utf-8")
        self.handler.on_moved(FileMovedEvent(str(a), str(b)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.FILE_MOVED)
        self.assertEqual(events[0].path, str(a))
        self.assertEqual(events[0].dest_path, str(b))

        # 2. File move selected -> unselected -> FILE_DELETED(src)
        out_file = self.backup / "b.txt"
        b.rename(out_file)
        self.handler.on_moved(FileMovedEvent(str(b), str(out_file)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.FILE_DELETED)
        self.assertEqual(events[0].path, str(b))

        # 3. File move unselected (or .tmp) -> selected -> FILE_CREATED(dest)
        in_file = self.docs / "c.txt"
        out_file.rename(in_file)
        self.handler.on_moved(FileMovedEvent(str(out_file), str(in_file)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.FILE_CREATED)
        self.assertEqual(events[0].path, str(in_file))

        # 4. Directory move within selected -> DIR_MOVED
        d_new = self.docs / "RenamedWork"
        self.work.rename(d_new)
        self.handler.on_moved(DirMovedEvent(str(self.work), str(d_new)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.DIR_MOVED)

        # 5. Directory move selected -> unselected -> DIR_DELETED
        d_out = self.backup / "MovedOut"
        d_new.rename(d_out)
        self.handler.on_moved(DirMovedEvent(str(d_new), str(d_out)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.DIR_DELETED)
        self.assertEqual(events[0].path, str(d_new))

        # 6. Directory move unselected -> selected -> RECONCILE_DIR
        d_back = self.docs / "MovedBack"
        d_out.rename(d_back)
        self.handler.on_moved(DirMovedEvent(str(d_out), str(d_back)))
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.RECONCILE_DIR)
        self.assertEqual(events[0].path, str(d_back))

    def test_reparse_point_events_ignored_and_error_triggers_reconcile(self):
        junction = self.docs / "ExternalLink"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(self.outside)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and junction.exists():
            linked_file = self.outside / "leak.txt"
            linked_file.write_text("leak", encoding="utf-8")
            self.handler.on_created(FileCreatedEvent(str(junction / "leak.txt")))
            self.assertEqual(self._drain(), [])

        self.handler.on_error(str(self.docs), "buffer_overflow")
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_type, EventType.RECONCILE_DIR)
        self.assertEqual(events[0].path, str(self.docs))
        self.assertEqual(events[0].reason, "buffer_overflow")


class TestWatchdogWatcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "home"
        self.docs = self.root / "Documents"
        self.work = self.docs / "Work"
        self.unselected = self.root / "Downloads"
        for d in (self.docs, self.work, self.unselected):
            d.mkdir(parents=True, exist_ok=True)

        self.db_path = Path(self.tmp.name) / "search.db"
        self.validator = PathValidator(root_dir=self.root)
        self.store = FolderStore(db_path=self.db_path, validator=self.validator)
        self.queue = CoalescingEventQueue(debounce_seconds=0.05, validator=self.validator)
        self.watcher = WatchdogWatcher(
            folder_store=self.store,
            event_sink=self.queue,
            validator=self.validator,
        )

    def tearDown(self):
        self.watcher.stop()
        self.queue.close()
        self.store.close()
        self.tmp.cleanup()

    def _wait_for_events(self, predicate, timeout: float = 4.0):
        deadline = time.monotonic() + timeout
        collected = []
        while time.monotonic() < deadline:
            ev = self.queue.pop_ready()
            if ev is not None:
                collected.append(ev)
                self.queue.mark_done(ev)
                if predicate(collected):
                    return collected
            time.sleep(0.03)
        return collected

    def test_empty_selection_and_single_root_watch_replacement(self):
        self.assertIsInstance(self.watcher, EventProvider)

        # No root selected -> stays idle.
        self.watcher.start()
        self.assertFalse(self.watcher.is_running())
        self.assertEqual(self.watcher.watched_paths(), [])

        # Select Documents -> schedules Documents watch.
        self.store.configure_initial_root("Documents")
        self.watcher.refresh_watches()
        self.assertTrue(self.watcher.is_running())
        self.assertEqual(self.watcher.watched_paths(), [self.docs])

        # Initiate recovery -> stops watching old root.
        self.store.initiate_recovery("user_requested")
        self.watcher.refresh_watches()
        self.assertFalse(self.watcher.is_running())
        self.assertEqual(self.watcher.watched_paths(), [])

        # Complete recovery transition to Downloads -> watches new root.
        res = self.store.begin_root_recovery("Downloads")
        self.assertTrue(res.ok)
        self.watcher.refresh_watches()
        self.assertTrue(self.watcher.is_running())
        self.assertEqual(self.watcher.watched_paths(), [self.unselected])

        self.watcher.stop()
        self.assertFalse(self.watcher.is_running())

    def test_live_watchdog_create_modify_rename_delete(self):
        self.store.configure_initial_root("Documents")
        self.watcher.start()
        self.assertTrue(self.watcher.is_running())

        # Unselected folder activity must be ignored.
        ignored = self.unselected / "ignored.txt"
        ignored.write_text("not watched", encoding="utf-8")

        # Create + modify in selected folder.
        live_file = self.work / "live.txt"
        live_file.write_text("hello watchdog", encoding="utf-8")
        events = self._wait_for_events(
            lambda evs: any(
                e.event_type in (EventType.FILE_CREATED, EventType.FILE_MODIFIED)
                and e.path == str(live_file)
                for e in evs
            )
        )
        self.assertTrue(
            any(e.path == str(live_file) for e in events),
            f"Expected live event for {live_file}, got {events}",
        )
        self.assertFalse(any(e.path == str(ignored) for e in events))

        # Rename inside selected folder.
        renamed = self.work / "live_renamed.txt"
        live_file.rename(renamed)
        events = self._wait_for_events(
            lambda evs: any(
                e.event_type == EventType.FILE_MOVED
                and e.dest_path == str(renamed)
                for e in evs
            )
        )
        self.assertTrue(
            any(
                e.event_type == EventType.FILE_MOVED
                and e.path == str(live_file)
                and e.dest_path == str(renamed)
                for e in events
            ),
            f"Expected FILE_MOVED to {renamed}, got {events}",
        )

        # Delete inside selected folder.
        renamed.unlink()
        events = self._wait_for_events(
            lambda evs: any(
                e.event_type == EventType.FILE_DELETED and e.path == str(renamed)
                for e in evs
            )
        )
        self.assertTrue(
            any(
                e.event_type == EventType.FILE_DELETED and e.path == str(renamed)
                for e in events
            ),
            f"Expected FILE_DELETED for {renamed}, got {events}",
        )


if __name__ == "__main__":
    unittest.main()

