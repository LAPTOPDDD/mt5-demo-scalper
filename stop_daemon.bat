@echo off
rem Мягкая остановка: демон проверяет флаг в каждом цикле и выходит сам.
cd /d "%~dp0"
echo stop > scalp_stop.flag
echo Stop flag created. Daemon will exit within a few seconds.
timeout /t 4 >nul
