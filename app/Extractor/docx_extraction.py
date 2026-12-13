from docx import Document
import os

def extract_docx(file_path : str) :        
    doc = Document(file_path)
    text = ""

    for paragraph in doc.paragraphs :
        text += paragraph.text
        text += "\n"

    return text