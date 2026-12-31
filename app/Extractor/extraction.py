import os
import unicodedata

from app.Extractor.docx_extraction import extract_docx
from app.Extractor.pdf_extraction import extract_pdf
from app.Extractor.text_extraction import extract_text
from app.config import TEXT_NFKC_NORMALIZE


def extraction(file_path: str):
    extractors = {
        ".pdf": extract_pdf,
        ".docx": extract_docx,
        ".txt": extract_text,
        ".md": extract_text,
    }

    ext = os.path.splitext(file_path)[1].lower()
    if ext not in extractors:
        return None
    text = extractors[ext](file_path)
    if text is not None and TEXT_NFKC_NORMALIZE:
        return unicodedata.normalize("NFKC", text)
    return text
