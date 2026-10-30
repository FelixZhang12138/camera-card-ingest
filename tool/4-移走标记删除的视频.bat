@echo off
rem Move videos marked delete (with XML and proxy) into a to-delete folder. Nothing is deleted.
call "%~dp0cull\_findpy.cmd" || exit /b 1
%PY% "%~dp0cull\cull.py" vapply
echo.
pause
