@echo off
rem Start LiveRF from source: uses .venv (install_windows.bat) or a conda env called "liverf".
cd /d "%~dp0"
set "PYW="
if exist ".venv\Scripts\pythonw.exe" set "PYW=.venv\Scripts\pythonw.exe"
for %%D in ("%USERPROFILE%\miniconda3" "%USERPROFILE%\anaconda3" "%USERPROFILE%\Anaconda" "%LOCALAPPDATA%\miniconda3" "%ProgramData%\miniconda3") do (
    if not defined PYW if exist "%%~D\envs\liverf\pythonw.exe" set "PYW=%%~D\envs\liverf\pythonw.exe"
)
if not defined PYW (
    echo LiveRF is not installed yet - run install_windows.bat, or make the conda env "liverf".
    pause
    exit /b 1
)
if /i "%1"=="debug" (
    rem "run_windows.bat debug" keeps a console open so error messages stay visible
    "%PYW:pythonw.exe=python.exe%" live_rf.py
    pause
) else (
    start "" "%PYW%" live_rf.py
)
