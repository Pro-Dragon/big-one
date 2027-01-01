# Build standalone per-user Windows 11 NSIS installer for Big-one Beta.
# Usage (from repository root):
#   .\scripts\build_release.ps1
# Optional: pass -EmbedZip <path> to avoid downloading embeddable Python.

param(
    [string]$PythonVersion = "3.14.0",
    [string]$EmbedZip = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$StageRoot = Join-Path $RepoRoot "dist_release"
$EngineDir = Join-Path $StageRoot "engine"
$VenvSite = Join-Path $RepoRoot ".venv\Lib\site-packages"

if (-not (Test-Path -LiteralPath $VenvSite)) {
    throw "Missing .venv\Lib\site-packages. Run 'uv sync' first."
}

Write-Host "[1/6] Cleaning staging directory: $EngineDir"
if (Test-Path -LiteralPath $EngineDir) {
    Remove-Item -LiteralPath $EngineDir -Recurse -Force
}
New-Item -ItemType Directory -Path $EngineDir -Force | Out-Null

Write-Host "[2/6] Installing embeddable Python $PythonVersion (x64)"
if (-not $EmbedZip) {
    $EmbedZip = Join-Path $StageRoot "python-$PythonVersion-embed-amd64.zip"
    if (-not (Test-Path -LiteralPath $EmbedZip)) {
        $url = "https://www.python.org/ftp/python/$PythonVersion/python-$PythonVersion-embed-amd64.zip"
        Write-Host "  Downloading $url"
        Invoke-WebRequest -Uri $url -OutFile $EmbedZip
    }
}
Expand-Archive -LiteralPath $EmbedZip -DestinationPath $EngineDir -Force

# Enable `import site` and expose `engine/` + `Lib\site-packages` in embeddable Python.
$pth = Get-ChildItem -LiteralPath $EngineDir -Filter "python*._pth" | Select-Object -First 1
if (-not $pth) {
    throw "Could not find python*._pth in embeddable Python archive."
}
$zipName = (Get-ChildItem -LiteralPath $EngineDir -Filter "python*.zip" | Select-Object -First 1).Name
Set-Content -LiteralPath $pth.FullName -Encoding ascii -Value @(
    $zipName
    "."
    "Lib\site-packages"
    "import site"
)

Write-Host "[3/6] Copying application code and Python packages (excluding PySide6)"
Copy-Item -LiteralPath (Join-Path $RepoRoot "app") -Destination (Join-Path $EngineDir "app") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot "models") -Destination (Join-Path $EngineDir "models") -Recurse -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot "open_files.py") -Destination (Join-Path $EngineDir "open_files.py") -Force -ErrorAction SilentlyContinue
Copy-Item -LiteralPath (Join-Path $RepoRoot "LICENSE") -Destination (Join-Path $EngineDir "LICENSE") -Force
Copy-Item -LiteralPath (Join-Path $RepoRoot "THIRD_PARTY_NOTICES.md") -Destination (Join-Path $EngineDir "THIRD_PARTY_NOTICES.md") -Force

# Drop dev-only GUI packages & caches so the installer stays compact.
$DestSite = Join-Path $EngineDir "Lib\site-packages"
New-Item -ItemType Directory -Path $DestSite -Force | Out-Null
$ExcludeDirs = @(
    "PySide6",
    "shiboken6",
    "__pycache__",
    "tests",
    "test"
)
Get-ChildItem -LiteralPath $VenvSite | ForEach-Object {
    $name = $_.Name
    if ($name -like "PySide6*" -or $name -like "shiboken6*" -or $name -like "pyside6*") {
        return
    }
    if ($ExcludeDirs -contains $name) {
        return
    }
    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $DestSite $name) -Recurse -Force
}
# Remove stray __pycache__ directories and GUI-only app/gui folder.
Get-ChildItem -LiteralPath (Join-Path $EngineDir "app") -Directory -Recurse -Filter "__pycache__" |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
if (Test-Path -LiteralPath (Join-Path $EngineDir "app\gui")) {
    Remove-Item -LiteralPath (Join-Path $EngineDir "app\gui") -Recurse -Force
}

Write-Host "[4/6] Bundling offline all-MiniLM-L6-v2 model and NLTK punkt_tab"
$HfSnapshots = Join-Path $env:USERPROFILE ".cache\huggingface\hub\models--sentence-transformers--all-MiniLM-L6-v2\snapshots"
$LatestSnap = Get-ChildItem -LiteralPath $HfSnapshots -Directory -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $LatestSnap) {
    throw "Local all-MiniLM-L6-v2 cache not found under $HfSnapshots."
}
$ModelDest = Join-Path $EngineDir "models\all-MiniLM-L6-v2"
New-Item -ItemType Directory -Path $ModelDest -Force | Out-Null
Copy-Item -Path (Join-Path $LatestSnap.FullName "*") -Destination $ModelDest -Recurse -Force

$NltkSrc = Join-Path $env:APPDATA "nltk_data\tokenizers\punkt_tab"
if (-not (Test-Path -LiteralPath $NltkSrc)) {
    throw "Local NLTK punkt_tab not found at $NltkSrc."
}
$NltkDest = Join-Path $EngineDir "nltk_data\tokenizers\punkt_tab"
New-Item -ItemType Directory -Path (Split-Path $NltkDest -Parent) -Force | Out-Null
Copy-Item -LiteralPath $NltkSrc -Destination $NltkDest -Recurse -Force

# Marker tells both Rust launcher and Python config to run in packaged mode
# (`%LOCALAPPDATA%\Big-one\` writable data dir, bundled model/nltk, rotating daemon.log).
New-Item -ItemType File -Path (Join-Path $EngineDir ".bigone_packaged") -Force | Out-Null

Write-Host "[5/6] Building Tauri NSIS installer"
if (-not $env:RUSTUP_HOME -and (Test-Path "D:\dev\rustup")) { $env:RUSTUP_HOME = "D:\dev\rustup" }
if (-not $env:CARGO_HOME -and (Test-Path "D:\dev\cargo")) {
    $env:CARGO_HOME = "D:\dev\cargo"
    $env:PATH = "$env:CARGO_HOME\bin;$env:PATH"
}
Push-Location (Join-Path $RepoRoot "ui")
try {
    npm run build
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    npx tauri build --bundles nsis --config src-tauri/tauri.release.conf.json
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    Pop-Location
}

Write-Host "[6/6] Collecting installer and SHA-256 checksum"
$NsisDir = Join-Path $RepoRoot "ui\src-tauri\target\release\bundle\nsis"
$SetupExe = Get-ChildItem -LiteralPath $NsisDir -Filter "*-setup.exe" |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $SetupExe) {
    throw "NSIS installer not found in $NsisDir."
}
$OutExe = Join-Path $StageRoot $SetupExe.Name
Copy-Item -LiteralPath $SetupExe.FullName -Destination $OutExe -Force
$Hash = (Get-FileHash -LiteralPath $OutExe -Algorithm SHA256).Hash.ToLowerInvariant()
Set-Content -LiteralPath (Join-Path $StageRoot "SHA256SUMS.txt") -Encoding ascii -Value "$Hash  $($SetupExe.Name)"

Write-Host "Release ready: $OutExe"
Write-Host "SHA-256:       $Hash"

