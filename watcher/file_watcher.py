from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

import time
WATCH_FOLDER = "/mnt/c/users"

class FileChangeHandler(FileSystemEventHandler): 
    def on_created(self, event) :
        if event.is_directory :
            return

        print(f"File Created {event.src_path}")

    def on_modified(self, event) :
        if event.is_directory :
            return

        print(f"File Modified {event.src_path}")

    def on_deleted(self, event) :
        if event.is_directory :
            return

        print(f"File Deleted {event.src_path}")

    def on_moved(self, event) :
        if event.is_directory :
            return

        print(
            f"MOVED:\n"
            f"   From: {event.src_path}\n"
            f"   To:   {event.dest_path}"
        )

event_handler = FileChangeHandler()

observer = Observer()

observer.schedule(event_handler, WATCH_FOLDER, recursive=True)

observer.start()

try :
    while True:

        time.sleep(1)

except KeyboardInterrupt:
    print("\nStopping watcher...")
    observer.stop()

observer.join()