@echo off
cd /d "%~dp0" || exit /b 1
call SonaFerry.cmd %*
exit /b %errorlevel%
