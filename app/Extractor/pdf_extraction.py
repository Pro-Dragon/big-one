from pypdf import PdfReader

def extract_pdf(file_path) :
   reader = PdfReader(file_path)

   if reader.is_encrypted:
        return ""

   text = ""
   for page in reader.pages :
      text += page.extract_text()
      text += "\n"
   return text

