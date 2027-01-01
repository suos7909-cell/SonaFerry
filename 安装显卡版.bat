@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo NVIDIA CUDA 13 edition. Close SonaFerry before switching editions.
call SonaFerry.cmd --cuda --setup-only
set "rc=%errorlevel%"
if "%rc%"=="0" echo Done. Launch SonaFerry or refresh the voice importer.
pause
exit /b %rc%
