@echo off
rem Open the local culling page for photos and videos. Picks are saved automatically.
call "%~dp0cull\_findpy.cmd" || exit /b 1
%PY% "%~dp0cull\cull.py" serve
echo.
pause
