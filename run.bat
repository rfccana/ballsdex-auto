@echo off
cd /d "%~dp0"
title BallsDex Auto Collection
python ddx_lens_auto.py %*
echo.
echo Script stopped. Press any key to close this window.
pause >nul
