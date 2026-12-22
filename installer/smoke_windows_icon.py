"""Verify the installed Camera Wall window and Start menu shortcut on Windows."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import pythoncom
import win32api
import win32con
import win32gui
import win32process
from win32com.propsys import propsys, pscon
from win32com.shell import shell, shellcon


def find_window(title):
    windows = []

    def collect(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) == title:
            windows.append(hwnd)

    deadline = monotonic() + 20
    while monotonic() < deadline:
        win32gui.EnumWindows(collect, None)
        if windows:
            return windows[0]
        sleep(0.2)
    raise AssertionError(f"The installed launcher did not open {title!r}")


def verify_installation(target):
    app_id = "CameraWall.Desktop"

    launcher = target / "CameraWall.exe"
    assert launcher.is_file(), "Missing desktop launcher"
    assert win32gui.ExtractIconEx(str(launcher), -1) > 0, "Launcher has no embedded icon"

    programs = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAMS, 0, 0))
    shortcut = pythoncom.CoCreateInstance(
        shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
    )
    shortcut_path = programs / "Camera Wall.lnk"
    shortcut.QueryInterface(pythoncom.IID_IPersistFile).Load(str(shortcut_path))
    icon_path, icon_index = shortcut.GetIconLocation()
    assert (Path(icon_path), icon_index) == (launcher, 0), "Shortcut icon points elsewhere"
    properties = shortcut.QueryInterface(propsys.IID_IPropertyStore)
    assert properties.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() == app_id

    # Launch the real application with an isolated profile. Calling the icon
    # helpers on a test window cannot catch failures in the startup sequence.
    version = json.loads((target / "version.json").read_text(encoding="utf-8"))["version"]
    (target / ".venv" / ".camera-wall-ready").touch()
    state = target / ".camera-wall-update"
    state.mkdir(exist_ok=True)
    (state / "startup-check").write_text("off", encoding="ascii")
    with TemporaryDirectory() as profile:
        settings = Path(profile) / "CameraWall"
        settings.mkdir()
        (settings / "window.json").write_text(json.dumps({"size": [1180, 775], "maximized": True}))
        env = {**os.environ, "LOCALAPPDATA": profile}
        process = subprocess.Popen([str(launcher)], env=env)
        hwnd = None
        try:
            hwnd = find_window(f"Camera Wall {version}")
            _, owner_pid = win32process.GetWindowThreadProcessId(hwnd)
            owner = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ,
                                         False, owner_pid)
            try:
                owner_image = Path(win32process.GetModuleFileNameEx(owner, 0))
            finally:
                owner.Close()
            assert owner_pid == process.pid and owner_image == launcher, f"Window belongs to {owner_image}"
            for icon_kind in (win32con.ICON_SMALL, win32con.ICON_BIG):
                icon = win32gui.SendMessage(hwnd, win32con.WM_GETICON, icon_kind, 0)
                assert icon, f"Window icon missing for WM_GETICON type {icon_kind}"
            properties = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
            assert properties.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() == app_id
            command = subprocess.list2cmdline([str(launcher)])
            assert properties.GetValue(pscon.PKEY_AppUserModel_RelaunchCommand).GetValue() == command
        finally:
            if hwnd is not None:
                win32gui.SendMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=5)


if __name__ == "__main__":
    verify_installation(Path(sys.argv[1]).resolve())
