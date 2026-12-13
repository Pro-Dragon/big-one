from service.usn_decoder import decode_reason


def main():
    test_reasons = [
        0x00000100,  # CREATE
        0x00000200,  # DELETE
        0x00001000,  # RENAME OLD
        0x00002000,  # RENAME NEW
        0x00000003,  # OVERWRITE + EXTEND
    ]

    for reason in test_reasons:
        print(f"0x{reason:08X} -> {decode_reason(reason)}")


if __name__ == "__main__":
    main()