from app.Extractor.pdf_extraction import extract_pdf
from app.Extractor.docx_extraction import extract_docx
from app.Extractor.text_extraction import extract_text
import os 


def extraction(file_path: str) :
    
    extractors = {
        ".pdf": extract_pdf,
        ".docx": extract_docx,
        ".txt": extract_text,
        ".md": extract_text,
    }
    
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in extractors :
        return None
    extract = extractors[ext]
    return extract(file_path)

    
