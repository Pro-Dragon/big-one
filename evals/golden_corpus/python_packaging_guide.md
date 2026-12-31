# Modern Python Environments and Packaging
Declare project metadata, Python version bounds, and dependencies inside `pyproject.toml`. Use `uv` or `python -m venv` to create isolated virtual environments per repository so global site-packages stay clean and builds remain reproducible.
Prefer prebuilt binary wheels (`.whl`) over source distributions (`.tar.gz`) when installing native C or Rust extensions such as PyArrow, NumPy, or pythonnet. Lock exact dependency versions before deploying production services or building desktop bundles.
