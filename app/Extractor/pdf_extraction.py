import json
import logging
import os
from pathlib import Path
import subprocess
import tempfile

from pypdf import PdfReader

from app.config import (
    PDF_OCR_ENABLED,
    PDF_OCR_MAX_PAGES,
    PDF_OCR_MIN_CHARS,
    PDF_OCR_RENDER_WIDTH,
    PDF_OCR_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_WIN_OCR_SCRIPT = r"""
param([string]$InputJson)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]
function Await($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
function AwaitAction($WinRtAction) {
    $netTask = $asTaskAction.Invoke($null, @($WinRtAction))
    $netTask.Wait(-1) | Out-Null
}
[Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime] | Out-Null

$ocr = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $ocr) { Write-Output "{}"; exit 0 }
$payload = Get-Content -LiteralPath $InputJson -Raw -Encoding UTF8 | ConvertFrom-Json
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($payload.path)) ([Windows.Storage.StorageFile])
$pdf = Await ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
$out = @{}
foreach ($pidx in $payload.pages) {
    $idx = [uint32]$pidx
    if ($idx -ge $pdf.PageCount) { continue }
    $stream = $null
    try {
        $page = $pdf.GetPage($idx)
        $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
        $opts = New-Object Windows.Data.Pdf.PdfPageRenderOptions
        $opts.DestinationWidth = [uint32]$payload.width
        AwaitAction ($page.RenderToStreamAsync($stream, $opts))
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($ocr.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
        $out["$idx"] = $res.Text
    } catch {
        $out["$idx"] = ""
    } finally {
        if ($null -ne $stream) { $stream.Dispose() }
    }
}
$out | ConvertTo-Json -Compress -Depth 2
"""


def _page_has_images(page) -> bool:
    try:
        return len(page.images) > 0
    except Exception:
        return False


def ocr_pdf_pages_windows(
    file_path: str | os.PathLike[str],
    page_indices: list[int],
    *,
    render_width: int = PDF_OCR_RENDER_WIDTH,
    timeout_seconds: float = PDF_OCR_TIMEOUT_SECONDS,
) -> dict[int, str]:
    """Run offline Windows 11 built-in OCR (WinRT) on selected PDF pages.

    Passes file paths via a UTF-8 JSON temp file (never interpolated into script
    text) and uses ``CREATE_NO_WINDOW`` so no console flashes in desktop mode.
    Returns ``{page_index: extracted_text}``; degrades gracefully to ``{}``.
    """
    if not page_indices or os.name != "nt":
        return {}
    abs_path = os.path.normpath(os.path.abspath(str(file_path)))
    if not os.path.isfile(abs_path):
        return {}

    payload = {
        "path": abs_path,
        "pages": [int(idx) for idx in page_indices],
        "width": max(600, int(render_width)),
    }
    try:
        with tempfile.TemporaryDirectory(prefix="bigone_ocr_") as td:
            ps_path = Path(td) / "ocr.ps1"
            in_path = Path(td) / "job.json"
            ps_path.write_text(_WIN_OCR_SCRIPT, encoding="utf-8")
            in_path.write_text(json.dumps(payload), encoding="utf-8")
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ps_path),
                    "-InputJson",
                    str(in_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(1.0, float(timeout_seconds)),
                creationflags=_CREATE_NO_WINDOW,
            )
    except Exception as exc:
        logger.debug("Windows OCR skipped for %s: %s", abs_path, exc)
        return {}

    if proc.returncode != 0 or not proc.stdout.strip():
        logger.debug(
            "Windows OCR returned code=%s for %s: %s",
            proc.returncode,
            abs_path,
            proc.stderr.strip()[:200],
        )
        return {}

    try:
        raw = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception as exc:
        logger.debug("Windows OCR JSON parse failed for %s: %s", abs_path, exc)
        return {}

    if not isinstance(raw, dict):
        return {}
    out: dict[int, str] = {}
    for key, val in raw.items():
        if isinstance(val, str) and val.strip():
            try:
                out[int(key)] = val.strip()
            except ValueError:
                continue
    return out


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
    ocr_pages: list[int] = []
    can_ocr = (
        PDF_OCR_ENABLED
        and os.name == "nt"
        and isinstance(file_path, (str, os.PathLike))
        and PDF_OCR_MAX_PAGES > 0
    )

    for idx, page in enumerate(reader.pages):
        page_text = page.extract_text() or ""
        parts.append(page_text)
        if (
            can_ocr
            and len(ocr_pages) < PDF_OCR_MAX_PAGES
            and len(page_text.strip()) < PDF_OCR_MIN_CHARS
            and _page_has_images(page)
        ):
            ocr_pages.append(idx)

    if ocr_pages:
        ocr_map = ocr_pdf_pages_windows(file_path, ocr_pages)
        for idx, ocr_text in ocr_map.items():
            if 0 <= idx < len(parts):
                existing = parts[idx].strip()
                parts[idx] = f"{existing}\n{ocr_text}".strip() if existing else ocr_text

    return "\n".join(parts)
