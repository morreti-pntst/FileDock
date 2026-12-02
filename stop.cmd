@echo off
setlocal
call "%~dp0start.cmd" --stop
exit /b %errorlevel%
