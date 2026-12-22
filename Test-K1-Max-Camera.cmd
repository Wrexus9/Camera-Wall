@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" "boot_camera_wall.py" --test-k1-camera
) else (
    py -3 "boot_camera_wall.py" --test-k1-camera
)
if errorlevel 1 pause
