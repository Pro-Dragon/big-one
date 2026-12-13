import time
import logging

from service.config import VOLUME, STATE_DB
from service.state_store import StateStore
from service.usn_reader import USNReader
from service.change_processor import ChangeProcessor
from service.deduplicator import Deduplicator
from service.bootstrap import build_initial_state

# Set up simple console logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger("BigOneService")

def test_live_usn():
    print("="*60)
    print(" LIVE USN TESTER ")
    print("="*60)
    print("Initializing components...")

    store = StateStore(STATE_DB)
    reader = USNReader(VOLUME)
    processor = ChangeProcessor(store)
    deduplicator = Deduplicator()

    try:
        reader.open()
        print("[OK] Opened C:\\ volume successfully.")
    except PermissionError:
        print("\n[ERROR] Access Denied! You MUST run this script as Administrator.")
        return
    except Exception as e:
        print(f"\n[ERROR] Failed to open volume: {e}")
        return

    journal = reader.query_journal()
    print(f"Journal ID: {journal.UsnJournalID}")
    
    # We will use a temporary checkpoint for this live test.
    # We won't trigger the multi-hour full scan of C:\Users here unless the DB is empty.
    
    if store.count_files() == 0:
        print("\n[!] Database is empty. Building initial state (this may take a few minutes)...")
        build_initial_state(store)
        print("[OK] Initial state built.")

    # Start from the current end of the journal to only see NEW events from now on
    start_usn = journal.NextUsn
    print(f"\nListening for new events on C:\\Users starting at USN {start_usn}...")
    print("Go create, modify, rename, or delete a file in your Documents/Desktop to see it here!")
    print("Press Ctrl+C to stop.\n")

    try:
        while True:
            records, new_usn = reader.read(start_usn)
            
            changes = []
            for record in records:
                record_changes = processor.process_record(record)
                changes.extend(record_changes)

            # Deduplicate the rapid-fire USN events
            final_events = deduplicator.process(changes)

            for event in final_events:
                message = {
                    "version": 1,
                    "action": event.action.name,
                    "file_id": str(event.file_id),
                    "name": event.name,
                    "path": event.path,
                    "parent_id": str(event.parent_id) if event.parent_id else None,
                }
                import json
                print(json.dumps(message))

            start_usn = new_usn
            time.sleep(0.5)

    except KeyboardInterrupt:
        print("\nStopping live test.")
    finally:
        reader.close()
        store.close()

if __name__ == "__main__":
    test_live_usn()
