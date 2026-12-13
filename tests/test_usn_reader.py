from service.usn_reader import USNReader


reader = USNReader()

try:
    reader.open()

    journal = reader.query_journal()

    print("Journal ID:", journal.UsnJournalID)
    print("First USN:", journal.FirstUsn)
    print("Next USN:", journal.NextUsn)

    records, next_usn = reader.read(
        journal.FirstUsn
    )

    print("\nRecords:", len(records))
    print("Next USN:", next_usn)

    for record in records[:5]:
        print()
        print(record)

finally:
    reader.close()