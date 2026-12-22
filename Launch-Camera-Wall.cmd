@echo off
setlocal
cd /d "%~dp0"
if errorlevel 1 goto failed

if exist ".venv\Scripts\python.exe" goto check_tk
if exist "runtime\python.exe" (
    "runtime\python.exe" -m venv .venv
    if errorlevel 1 goto failed
    goto check_tk
)
py -3 -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
if not errorlevel 1 (
    py -3 -m venv .venv
    if errorlevel 1 goto failed
    goto check_tk
)
python -c "import sys; sys.exit(sys.version_info < (3, 12))" >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.12 or newer with Tcl/Tk and pip.
    echo https://www.python.org/downloads/windows/
    pause
    exit /b 1
)
python -m venv .venv
if errorlevel 1 goto failed

:check_tk
".venv\Scripts\python.exe" -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo This Python installation needs Tcl/Tk support. See README.md.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -c "from PIL import Image, ImageTk; import win32cred" >nul 2>&1
if errorlevel 1 (
    echo Setting up the Camera Wall desktop interface...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto failed
    ".venv\Scripts\python.exe" -c "from PIL import Image, ImageTk; import win32cred"
    if errorlevel 1 goto failed
)

if exist "ffmpeg.exe" goto launch
".venv\Scripts\python.exe" -c "import imageio_ffmpeg; imageio_ffmpeg.get_ffmpeg_exe()" >nul 2>&1
if not errorlevel 1 goto launch
echo Setting up FFmpeg for Camera Wall...
".venv\Scripts\python.exe" -m pip install --only-binary=:all: -r requirements-windows.txt
if errorlevel 1 goto ffmpeg_failed
".venv\Scripts\python.exe" -c "import imageio_ffmpeg; imageio_ffmpeg.get_ffmpeg_exe()"
if errorlevel 1 goto ffmpeg_failed

:launch
type nul > ".venv\.camera-wall-ready"
set "camera_wall_flag="
if /i "%~1"=="--demo" set "camera_wall_flag=--demo"
if exist "CameraWall.exe" (
    start "" "CameraWall.exe" %camera_wall_flag%
) else (
    start "" ".venv\Scripts\pythonw.exe" "boot_camera_wall.py" %camera_wall_flag%
)
if errorlevel 1 goto failed
exit /b 0

:ffmpeg_failed
echo FFmpeg setup failed. Camera Wall will still open.
echo If you have a portable Windows build, extract it and select
echo bin\ffmpeg.exe under Setup in the app.
pause
goto launch

:failed
echo See the message above and README.md.
pause
exit /b 1
