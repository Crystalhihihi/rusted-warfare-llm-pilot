@echo off
rem Real entry: starts the rebuilt controller, five seats and fast layer; never launches the game.
rem Offline verification: run-bridge.bat --offline-demo
cd /d "%~dp0..\bridge"
python -u pilot.py %*
pause
