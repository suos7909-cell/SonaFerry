@echo off
setlocal
cd /d "%~dp0" || exit /b 1
echo Optional X-VC for NVIDIA GPUs - about 5 GB plus dependencies.
echo Built with glm-4. See THIRD_PARTY_NOTICES.md for component licenses.
call SonaFerry.cmd --reference
set "rc=%errorlevel%"
if "%rc%"=="0" echo Done. Launch SonaFerry or refresh the voice importer.
pause
exit /b %rc%
