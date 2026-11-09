@echo off
setlocal
call "%~dp0run-with-agent.bat" public
exit /b %errorlevel%
