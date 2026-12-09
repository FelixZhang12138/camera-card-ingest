@echo off
rem Copy the second-round video picks into _待剪辑 by date. Originals are never changed.
call "%~dp0cull\_findpy.cmd" || exit /b 1
%PY% "%~dp0cull\cull.py" vexport
echo.
pause
