@echo off
rem Запуск демона. Работает из любой папки: путь берётся от расположения файла.
title MT5 scalp daemon
cd /d "%~dp0"
py -3.10 -u mt5_scalp_loop.py
echo.
echo Daemon stopped. Press any key to close.
pause >nul
