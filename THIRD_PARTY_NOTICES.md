# Third-Party Notices

Big-one bundles or relies on the following open-source projects and model assets:

| Component | License | Notes |
|---|---|---|
| **all-MiniLM-L6-v2** (`sentence-transformers`) | Apache-2.0 | 384-dimensional local sentence embedding model bundled for offline use |
| **PyTorch** | BSD-3-Clause | CPU tensor inference runtime |
| **Transformers** (Hugging Face) | Apache-2.0 | Model loading and tokenization |
| **Sentence-Transformers** | Apache-2.0 | Embedding encoder wrapper |
| **LanceDB** & **PyArrow** | Apache-2.0 | Embedded local vector storage |
| **NLTK** & **`punkt_tab`** | Apache-2.0 | Sentence tokenization and Porter stemming |
| **NumPy** / **SciPy** | BSD-3-Clause | Numerical utilities |
| **pypdf** | BSD-3-Clause | PDF text extraction |
| **python-docx** | MIT | DOCX paragraph and table extraction |
| **Watchdog** | Apache-2.0 | User-mode filesystem event notifications |
| **psutil** | BSD-3-Clause | Process inspection helpers |
| **pywin32** | PSF | Windows Named Pipe and OS integration |
| **cryptography** | Apache-2.0 / BSD-3-Clause | Transitive dependency |
| **Tauri** | MIT / Apache-2.0 | Native Windows desktop shell (uses system WebView2) |
| **React** / **TypeScript** / **Vite** | MIT / Apache-2.0 / MIT | Desktop frontend UI |
| **Chakra Petch** & **JetBrains Mono** (`@fontsource*`) | SIL OFL 1.1 | Bundled offline UI and monospace fonts |

Windows 11 built-in OCR (`Windows.Data.Pdf` and `Windows.Media.Ocr`) is provided by Microsoft Windows at runtime and is not redistributed inside the Big-one installer.

