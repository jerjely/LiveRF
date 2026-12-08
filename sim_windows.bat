@echo off
rem Simulator only (fake Open Ephys + fake VisRig) in a console - e.g. on the VisRig PC to test the network.
rem The LiveRF app can also start it itself: Tools -> Start simulator.
cd /d "%~dp0"
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
for %%D in ("%USERPROFILE%\miniconda3" "%USERPROFILE%\anaconda3" "%USERPROFILE%\Anaconda" "%LOCALAPPDATA%\miniconda3" "%ProgramData%\miniconda3") do (
    if not defined PY if exist "%%~D\envs\liverf\python.exe" set "PY=%%~D\envs\liverf\python.exe"
)
if not defined PY (
    echo LiveRF is not installed yet - run install_windows.bat first.
    pause
    exit /b 1
)
"%PY%" live_rf.py --sim %*
pause
