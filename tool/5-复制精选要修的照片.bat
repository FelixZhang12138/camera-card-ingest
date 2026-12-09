@echo off
rem Copy the second-round picks (the ones to retouch) into _待修图精选 by category. Originals are never changed.
call "%~dp0cull\_findpy.cmd" || exit /b 1
%PY% "%~dp0cull\cull.py" apply --fine
echo.
pause
