@echo off
rem Copy picked photos (RAW when available) into the to-retouch folder by category. Originals are never changed.
call "%~dp0cull\_findpy.cmd" || exit /b 1
%PY% "%~dp0cull\cull.py" apply
echo.
pause
