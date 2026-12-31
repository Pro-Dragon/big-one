from docx import Document


def extract_docx(file_path: str) -> str:
    """Extract paragraph and table text while ensuring the ZipFile handle closes."""
    parts: list[str] = []
    with open(file_path, "rb") as f:
        doc = Document(f)
        for paragraph in doc.paragraphs:
            if paragraph.text:
                parts.append(paragraph.text)
        seen_cells: set[int] = set()
        for table in doc.tables:
            for row in table.rows:
                row_texts: list[str] = []
                for cell in row.cells:
                    cell_id = id(cell._tc)
                    if cell_id in seen_cells:
                        continue
                    seen_cells.add(cell_id)
                    text = cell.text.strip()
                    if text:
                        row_texts.append(text)
                if row_texts:
                    parts.append(" | ".join(row_texts))
    return "\n".join(parts)
