@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo CPU edition for RVC. Close SonaFerry before switching editions.
call SonaFerry.cmd --cpu --setup-only
set "rc=%errorlevel%"
if "%rc%"=="0" echo Done. Launch SonaFerry or refresh the voice importer.
pause
exit /b %rc%
