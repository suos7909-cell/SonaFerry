@echo off
cd /d "%~dp0" || exit /b 1
call SonaFerry.cmd --speaker
if not errorlevel 1 echo Done. Restart SonaFerry to use speaker enrollment.
pause
