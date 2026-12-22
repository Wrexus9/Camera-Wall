"""Verify the installed Camera Wall window and Start menu shortcut on Windows."""

import ctypes
from pathlib import Path
import subprocess
import sys
import tkinter as tk

import pythoncom
import win32con
import win32gui
from win32com.propsys import propsys, pscon
from win32com.shell import shell, shellcon


def verify_installation(target):
    sys.path.insert(0, str(target))
    from camera_wall import WINDOWS_APP_ID, set_taskbar_pin_target, set_window_icon

    launcher = target / "CameraWall.exe"
    assert launcher.is_file(), "Missing desktop launcher"
    assert win32gui.ExtractIconEx(str(launcher), -1) > 0, "Launcher has no embedded icon"

    programs = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAMS, 0, 0))
    shortcut = pythoncom.CoCreateInstance(
        shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
    )
    shortcut.QueryInterface(pythoncom.IID_IPersistFile).Load(str(programs / "Camera Wall.lnk"))
    icon_path, icon_index = shortcut.GetIconLocation()
    assert (Path(icon_path), icon_index) == (launcher, 0), "Shortcut icon points elsewhere"
    properties = shortcut.QueryInterface(propsys.IID_IPropertyStore)
    assert properties.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() == WINDOWS_APP_ID

    assert ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_ID) == 0
    root = tk.Tk()
    try:
        set_window_icon(root)
        root.update()
        set_taskbar_pin_target(root)
        hwnd = win32gui.GetAncestor(root.winfo_id(), win32con.GA_ROOT)
        for icon_kind in (win32con.ICON_SMALL, win32con.ICON_BIG):
            icon = win32gui.SendMessage(hwnd, win32con.WM_GETICON, icon_kind, 0)
            assert icon, f"Window icon missing for WM_GETICON type {icon_kind}"
        properties = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        assert properties.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() == WINDOWS_APP_ID
        command = subprocess.list2cmdline([str(launcher)])
        assert properties.GetValue(pscon.PKEY_AppUserModel_RelaunchCommand).GetValue() == command
    finally:
        root.destroy()


if __name__ == "__main__":
    verify_installation(Path(sys.argv[1]).resolve())
