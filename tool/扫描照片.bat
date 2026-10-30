@echo off
rem Scan photos: thumbnails, sharpness, exposure, burst grouping. Needs Pillow + numpy.
call "%~dp0cull\_findpy.cmd" || exit /b 1
%PY% "%~dp0cull\cull.py" scan
echo.
pause
