@echo off
rem Copy photos/videos from a camera card into this archive, sorted by date, with MD5 verification.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ingest-card.ps1" %*
echo.
pause
