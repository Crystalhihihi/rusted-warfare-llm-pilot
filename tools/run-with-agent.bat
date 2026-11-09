@echo off
setlocal
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "GAME_DIR=D:\SteamLibrary\steamapps\common\Rusted Warfare"
set "AGENT_DIR=%ROOT%\agent"
set "AGENT_JAR=%AGENT_DIR%\dist\rw-rebuild-agent.jar"
set "AGENT_LOG=%AGENT_DIR%\logs\rw-rebuild-agent.log"
set "GIT_BASH=C:\Program Files\Git\bin\bash.exe"
set "AGENT_OPTIONS=log=%AGENT_LOG%,port=41234"
if /I not "%~1"=="public" set "AGENT_OPTIONS=%AGENT_OPTIONS%,allowMultiplayer=true"

if not exist "%AGENT_JAR%" (
  if not exist "%GIT_BASH%" (
    echo [ERROR] Agent jar is missing and Git Bash was not found.
    exit /b 1
  )
  "%GIT_BASH%" "%AGENT_DIR%/build.sh"
  if errorlevel 1 exit /b 1
)
if not exist "%AGENT_JAR%" (
  echo [ERROR] Build did not produce %AGENT_JAR%.
  exit /b 1
)
if not exist "%AGENT_DIR%\logs" mkdir "%AGENT_DIR%\logs"

netstat -ano | findstr ":41234" | findstr "LISTENING" >nul 2>nul
if not errorlevel 1 (
  echo [ERROR] Port 41234 is already listening. Close the old agent first.
  exit /b 1
)
powershell -NoProfile -Command "$running = Get-CimInstance Win32_Process -Filter \"Name='java.exe'\" | Where-Object { $_.CommandLine -and $_.CommandLine.Contains('com.corrodinggames.rts.java.Main') }; if ($running) { exit 1 }"
if errorlevel 1 (
  echo [ERROR] A Rusted Warfare JVM is already running. Close it before starting a new writer.
  exit /b 1
)
if not exist "%GAME_DIR%\jvm64\bin\java.exe" (
  echo [ERROR] Game JVM not found under %GAME_DIR%.
  exit /b 1
)
if not exist "%GAME_DIR%\game-lib.jar" (
  echo [ERROR] game-lib.jar not found. The game installation is incomplete.
  exit /b 1
)

start "Rusted Warfare + rebuild agent" /D "%GAME_DIR%" "%GAME_DIR%\jvm64\bin\java.exe" "-javaagent:%AGENT_JAR%=%AGENT_OPTIONS%" -Xmx1000M -Dfile.encoding=UTF-8 -Djava.library.path=. -cp "game-lib.jar;libs/*" com.corrodinggames.rts.java.Main
endlocal
