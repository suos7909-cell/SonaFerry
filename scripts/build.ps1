#requires -version 5.1
<#
.SYNOPSIS
    Build SonaFerry.exe from this repository.
.DESCRIPTION
    Creates (or reuses) .venv, installs client requirements, then runs PyInstaller
    against build/sonaferry.spec. Models, previews and driver packages must be placed
    beforehand -- they are not part of the repository.
#>
param(
    [string]$Python = "python",
    [switch]$SkipDeps
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv")) {
    & $Python -m venv .venv
}
$venvPy = Join-Path $root ".venv\Scripts\python.exe"

if (-not $SkipDeps) {
    & $venvPy -m pip install --upgrade pip
    & $venvPy -m pip install -r requirements.txt
    & $venvPy -m pip install pyinstaller
}

# sanity check before packing
& $venvPy -c "import sys; sys.path.insert(0,'src'); import voice_studio.ui; print('import ok', voice_studio.ui.__name__)"

& $venvPy -m PyInstaller --noconfirm --clean build/sonaferry.spec
Write-Host "Build finished: $root\dist\SonaFerry\SonaFerry.exe"
