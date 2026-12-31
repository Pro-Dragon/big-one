from pypdf import PdfReader


def extract_pdf(file_path) -> str:
    reader = PdfReader(file_path)

    # Empty-user-password (owner-restricted) PDFs remain readable even though
    # pypdf keeps `is_encrypted == True`.
    if reader.is_encrypted:
        try:
            if reader.decrypt("") == 0:
                return ""
        except Exception:
            return ""

    parts: list[str] = []
    for page in reader.pages:
        parts.append(page.extract_text() or "")
    return "\n".join(parts)
