@echo off
setlocal
cd /d "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONNOUSERSITE=1"
set "VOICE_STUDIO_USER_DATA=%LOCALAPPDATA%\SonaFerry"
echo SonaFerry 2.0.0 - Windows x64
if exist ".venv\Scripts\python.exe" goto setup
for %%A in (%*) do if /i "%%~A"=="--check" (
  echo Offline check requires an installed environment.
  exit /b 1
)
echo First start needs Internet access and several GB of disk space.
py -3.12 -c "import sys;sys.exit(sys.maxsize < 2**32)" >nul 2>&1
if not errorlevel 1 (
  py -3.12 -m venv .venv
  if errorlevel 1 goto failed
  goto setup
)
echo Preparing Python 3.12 with a verified uv installer ...
powershell.exe -NoProfile -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $dir=New-Item -Force -ItemType Directory -Path '.bootstrap'; $f=Join-Path $dir.FullName 'uv.zip'; Invoke-WebRequest -UseBasicParsing -Uri 'https://files.pythonhosted.org/packages/bf/58/06a44d31faa6c149eb8ff52b5f8788a1a7ab49a99600d648c49c96d0f53d/uv-0.14.0-py3-none-win_amd64.whl' -OutFile $f; if((Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash -ne 'bf2aa77b0798ddc74520593c4a89f37deca603761eec08a792587a934f42ecb3'){throw 'uv checksum mismatch'}; Add-Type -AssemblyName System.IO.Compression.FileSystem; $zip=[IO.Compression.ZipFile]::OpenRead($f); try {$uv=$zip.Entries | Where-Object Name -eq 'uv.exe' | Select-Object -First 1; [IO.Compression.ZipFileExtensions]::ExtractToFile($uv,(Join-Path $dir.FullName 'uv.exe'),$true)} finally {$zip.Dispose()}"
if errorlevel 1 goto failed
".bootstrap\uv.exe" venv --python 3.12 --seed .venv
if errorlevel 1 goto failed
:setup
".venv\Scripts\python.exe" -X utf8 scripts\setup_windows.py %*
if errorlevel 1 goto failed
if not "%~1"=="" exit /b 0
start "" ".venv\Scripts\pythonw.exe" -X utf8 run_sonaferry.py
exit /b 0
:failed
echo Setup failed. See docs\WINDOWS.md, then retry. Completed downloads are kept.
if "%~1"=="" pause
exit /b 1
