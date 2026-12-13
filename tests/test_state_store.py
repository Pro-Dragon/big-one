from service.state_store import StateStore


def main():
    store = StateStore("test_state.db")

    store.upsert_file(
        file_id=100,
        parent_id=50,
        name="test.txt",
        path=r"C:\Users\Test\test.txt",
        is_directory=False,
        last_usn=12345,
    )

    print("File:", store.get_file(100))
    print("Path:", store.get_path(100))

    store.save_checkpoint(
        volume="C:",
        journal_id=999,
        last_usn=12345,
    )

    print("Checkpoint:", store.get_checkpoint("C:"))

    store.delete_file(100)

    print("After delete:", store.get_file(100))

    store.close()


if __name__ == "__main__":
    main()