def extract_text(file_path: str) -> str:
    """Read TXT/MD safely across UTF-8 (with/without BOM), UTF-16 BOM, and CP1252."""
    with open(file_path, "rb") as f:
        raw = f.read()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")
