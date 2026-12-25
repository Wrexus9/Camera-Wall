"""Camera Wall desktop dashboard."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import uuid
import zipfile
from platform import version as os_version
from urllib.error import HTTPError
from urllib.parse import urlencode
import webbrowser
from io import BytesIO
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import filedialog, font as tkfont, messagebox, ttk
from time import monotonic

from PIL import Image, ImageDraw, ImageOps, ImageTk

from boot_camera_wall import ROOT
from credentials import CredentialStore
from updates import (
    CURRENT_CHANGES, CURRENT_VERSION, GITHUB_PAGE, STARTUP_FILE, activate, atomic_text,
    download_github_update, latest_github_update, stage_package, startup_updates_enabled,
    submit_bug_report,
)
from motion import (RECORDING_PREVIEW_SIZE, SENSITIVITY, camera_recording_folder, camera_slug, delete_expired_recordings,
                    expired_recordings, nvenc_available, recent_recordings, recording_details,
                    recording_preview)
from streams import (
    ANDROID, CREALITY, CREALITY_WEBRTC, CUSTOM, DEMO, FLASHFORGE, FOCUS_SIZE, GRID_SIZE, PROFILES, TAPO, Camera, Feed, MobileViewer, MOBILE_PORT, DESKTOP_FRAME_RATES, OnvifPanTilt, ensure_tailscale_serve,
)

BG = "#101419"
PANEL = "#1b222b"
BORDER = "#303a47"
SCREEN = "#090d12"
TEXT = "#edf2f7"
MUTED = "#a6b4c5"
ACCENT = "#a594f8"
GOOD = "#79dbb0"
WARN = "#f4c378"
OFFLINE = "#ff848d"
FONT = "Segoe UI" if os.name == "nt" else "DejaVu Sans"

CONFIG_ROOT = Path(os.environ.get("LOCALAPPDATA") or
                   os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
CONFIG_PATH = CONFIG_ROOT / "CameraWall" / "settings.json"
WINDOW_PATH = CONFIG_PATH.with_name("window.json")
MOBILE_PATH = CONFIG_PATH.with_name("mobile.json")
PERFORMANCE_PATH = CONFIG_PATH.with_name("performance.json")
LAYOUT_PROFILE_PATH = CONFIG_PATH.with_name("group-layouts.json")
DEFAULT_RECORDING_FOLDER = Path.home() / "Videos" / "Camera Wall"
ALL_GROUP = "All"
AUTOMATIC_GROUP = "Automatic"
MAX_RETENTION_DAYS = 36500
CAMERA_STATUS_ORDER = {"Online": 0, "Connecting": 1, "Sign in": 2, "Paused": 3, "Offline": 4}
DEFAULT_WINDOW_SIZE = (1180, 775)
MIN_WINDOW_SIZE = (730, 475)
SIDEBAR_TRANSITION_SECONDS = 0.22
SIDEBAR_COMPACT_WIDTH, SIDEBAR_EXPANDED_WIDTH = 218, 292
SIDEBAR_INSTANT, SIDEBAR_ANIMATED, SIDEBAR_OVERLAY = "Instant", "Animated", "Overlay"
SIDEBAR_MODES = (SIDEBAR_INSTANT, SIDEBAR_ANIMATED, SIDEBAR_OVERLAY)
HOLIDAY_THEMES = {
    "christmas": ("Christmas", "#3d946a"),
    "thanksgiving": ("Thanksgiving", "#a66235"),
    "easter": ("Easter", "#b798cc"),
    "july_fourth": ("Fourth of July", "#637cba"),
    "cinco_de_mayo": ("Cinco de Mayo", "#2d9e83"),
    "halloween": ("Halloween", "#ba633a"),
    "new_year": ("New Year’s", "#9c8e65"),
    "valentines": ("Valentine’s Day", "#a85b74"),
}
WINDOWS_APP_ID = "CameraWall.Desktop"
FIT_GRID, MAIN_GRID, CYCLE_GRID = "2 × 2", "Main + 3", "Cycle"
RESIZABLE_LAYOUTS = (FIT_GRID, MAIN_GRID)
WINDOW_FIT_LAYOUTS = (*RESIZABLE_LAYOUTS, CYCLE_GRID)
DEFAULT_CYCLE_SECONDS = 10
FIT_GAP = 8

def split_offsets(length, count, saved=(), minimum=115):
    """Return pixel boundaries for a full-span partition, constraining tiny panes."""
    if count <= 1:
        return [0, max(0, length)]
    length = max(0, length)
    minimum = min(max(1, minimum), length / count)
    values = list(saved) if len(saved) == count - 1 else [i / count for i in range(1, count)]
    result = [0]
    for i, value in enumerate(values, 1):
        value = value if isinstance(value, (int, float)) and 0 < value < 1 else i / count
        lower = result[-1] + minimum
        upper = length - (count - i) * minimum
        result.append(min(length, max(result[-1], round(max(lower, min(upper, length * value))))))
    result.append(length)
    return result

def load_group_layouts():
    try:
        data = json.loads(LAYOUT_PROFILE_PATH.read_text(encoding="utf-8"))
        return {key: value for key, value in data.items() if isinstance(key, str) and isinstance(value, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def easter_sunday(year):
    """Find Western Easter using the Gregorian computus."""
    golden_year = year % 19
    century, year_of_century = divmod(year, 100)
    century_quarters, century_remainder = divmod(century, 4)
    lunar_correction = (century - (century + 8) // 25 + 1) // 3
    epact = (19 * golden_year + century - century_quarters - lunar_correction + 15) % 30
    year_quarters, year_remainder = divmod(year_of_century, 4)
    weekday = (32 + 2 * century_remainder + 2 * year_quarters - epact - year_remainder) % 7
    late_moon = (golden_year + 11 * epact + 22 * weekday) // 451
    month, day = divmod(epact + weekday - 7 * late_moon + 114, 31)
    return date(year, month, day + 1)


def holiday_on(day, selected):
    if "new_year" in selected and (day.month, day.day) in ((12, 31), (1, 1)):
        return "new_year"
    year = day.year
    easter = easter_sunday(year)
    thanksgiving_week = date(year, 11, 22)
    thanksgiving = thanksgiving_week + timedelta(days=(3 - thanksgiving_week.weekday()) % 7)
    windows = {
        "christmas": (date(year, 12, 18), date(year, 12, 25)),
        "thanksgiving": (thanksgiving, thanksgiving + timedelta(days=3)),
        "easter": (easter - timedelta(days=2), easter),
        "july_fourth": (date(year, 7, 3), date(year, 7, 5)),
        "cinco_de_mayo": (date(year, 5, 5), date(year, 5, 5)),
        "halloween": (date(year, 10, 29), date(year, 10, 31)),
        "valentines": (date(year, 2, 14), date(year, 2, 14)),
    }
    return next((theme for theme, (start, end) in windows.items()
                 if theme in selected and start <= day <= end), None)


def load_window_settings():
    try:
        data = json.loads(WINDOW_PATH.read_text(encoding="utf-8"))
        width, height = data["size"]
        if type(width) is int and type(height) is int and width > 0 and height > 0:
            return (width, height), data.get("maximized") is True, data.get("sidebar_collapsed") is True
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return DEFAULT_WINDOW_SIZE, False, False


def set_window_icon(root):
    # Use the app artwork for Tk windows in both installed and updated copies.
    image = camera_wall_logo()
    icons = [ImageTk.PhotoImage(image.resize((size, size), Image.Resampling.LANCZOS), master=root)
             for size in (16, 32, 48, 256)]
    root.iconphoto(True, *icons)


def camera_wall_logo():
    image = Image.new("RGBA", (256, 256))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((10, 10, 246, 246), radius=54, fill=PANEL)
    draw.rounded_rectangle((48, 65, 208, 177), radius=16, fill=ACCENT)
    draw.rounded_rectangle((59, 76, 197, 166), radius=8, fill=BG)
    for x, y in ((73, 88), (133, 88), (73, 126), (133, 126)):
        draw.rounded_rectangle((x, y, x + 50, y + 27), radius=4, fill=ACCENT)
    draw.rounded_rectangle((97, 190, 159, 202), radius=6, fill=ACCENT)
    return image


def set_taskbar_pin_target(root):
    launcher = next((directory / "CameraWall.exe" for directory in (ROOT, ROOT.parent)
                     if (directory / "CameraWall.exe").is_file()), None)
    if launcher is None:
        return

    try:
        import pythoncom
        import pywintypes
        import win32con
        import win32gui
        from win32com.propsys import propsys, pscon
    except ImportError:
        return

    try:
        # Tk's widget handle belongs to the client area. The taskbar uses its wrapper.
        hwnd = win32gui.GetAncestor(root.winfo_id(), win32con.GA_ROOT)
        if not hasattr(root, "_launcher_icons"):
            large, small = win32gui.ExtractIconEx(str(launcher), 0)
            # Retain the handles for the window lifetime and reuse them on remap.
            root._launcher_icons = tuple(
                (kind, icons[0]) for kind, icons in
                ((win32con.ICON_BIG, large), (win32con.ICON_SMALL, small)) if icons
            )
        for kind, icon in root._launcher_icons:
            win32gui.SendMessage(hwnd, win32con.WM_SETICON, kind, icon)

        store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        properties = (
            # Explorer takes the shortcut icon from the launcher executable.
            (pscon.PKEY_AppUserModel_RelaunchCommand, subprocess.list2cmdline([str(launcher)])),
            (pscon.PKEY_AppUserModel_RelaunchDisplayNameResource, "Camera Wall"),
            # Write the ID last so the taskbar refresh sees the other properties.
            (pscon.PKEY_AppUserModel_ID, WINDOWS_APP_ID),
        )
        for key, value in properties:
            store.SetValue(key, propsys.PROPVARIANTType(value, pythoncom.VT_LPWSTR))
    except (pywintypes.error, pywintypes.com_error):
        pass


def load_settings():
    if not CONFIG_PATH.exists():
        return [], "Auto", "", str(DEFAULT_RECORDING_FOLDER), ALL_GROUP, 0, {}, set(), "", DEFAULT_CYCLE_SECONDS
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    cameras = [Camera(**record) for record in data.get("cameras", [])]
    for camera in cameras:
        camera.url()
    if len({camera.id for camera in cameras}) != len(cameras):
        raise ValueError("There are duplicate camera IDs.")
    layout = data.get("layout", "Auto")
    retention = data.get("retention_days", 0)
    groups = data.get("custom_groups", {})
    hidden = data.get("hide_offline_groups", [])
    cycle = data.get("cycle_seconds")
    if not isinstance(groups, dict):
        groups = {}
    return (
        cameras, layout if layout in Wall.LAYOUTS else "Auto", str(data.get("ffmpeg", "")),
        str(data.get("recording_folder") or DEFAULT_RECORDING_FOLDER),
        str(data.get("active_group") or ALL_GROUP),
        retention if type(retention) is int and 0 <= retention <= MAX_RETENTION_DAYS else 0,
        {name: ids for name, ids in groups.items() if name and isinstance(ids, list)
         and all(isinstance(camera_id, str) for camera_id in ids)},
        {name.casefold() for name in hidden if isinstance(name, str)} if isinstance(hidden, list) else set(),
        str(data.get("main_camera_id") or ""),
        cycle if type(cycle) is int and 1 <= cycle <= 3600 else DEFAULT_CYCLE_SECONDS,
    )


def save_settings(cameras, layout, ffmpeg, recording_folder, active_group, retention_days=0,
                  custom_groups=None, hide_offline_groups=(), main_camera_id="",
                  cycle_seconds=DEFAULT_CYCLE_SECONDS):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=CONFIG_PATH.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            json.dump({
                "cameras": [asdict(camera) for camera in cameras],
                "layout": layout, "ffmpeg": ffmpeg,
                "recording_folder": recording_folder, "active_group": active_group,
                "retention_days": retention_days,
                "custom_groups": custom_groups or {},
                "hide_offline_groups": sorted(hide_offline_groups),
                "main_camera_id": main_camera_id, "cycle_seconds": cycle_seconds,
            }, file, ensure_ascii=False, indent=2)
        temporary.replace(CONFIG_PATH)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def label(parent, content="", color=TEXT, size=10, bold=False, bg=BG, **kwargs):
    return tk.Label(
        parent, text=content, font=(FONT, size, "bold" if bold else "normal"),
        fg=color, bg=bg, **kwargs,
    )


def clip_duration_text(seconds):
    if seconds is None:
        return "—"
    minutes, remainder = divmod(round(seconds * 10), 600)
    seconds, tenths = divmod(remainder, 10)
    hours, minutes = divmod(minutes, 60)
    clock = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"
    return f"{clock}.{tenths}" if tenths else clock


def clip_size_text(size):
    if size is None:
        return "—"
    for unit, divisor in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if size >= divisor:
            return f"{size / divisor:.1f} {unit}"
    return f"{size} B"


def after_clicks(widget, count, action):
    clicks = 0
    previous = 0

    def clicked(event):
        nonlocal clicks, previous
        now = monotonic()
        clicks = clicks + 1 if now - previous <= 1.5 else 1
        previous = now
        if clicks == count:
            clicks = 0
            action()

    widget.bind("<Button-1>", clicked)


def show_test_pattern(panel, title):
    pattern = tk.Canvas(panel, height=92, width=336, bg=SCREEN, highlightthickness=0, cursor="hand2")
    pattern.pack(after=title, pady=(6, 0), anchor="w")
    colors = ("#ededed", "#ebdc45", "#54d8db", "#53c978", "#d464b3", "#e6615d", "#526ad2")
    for index, color in enumerate(colors):
        pattern.create_rectangle(index * 48, 0, (index + 1) * 48, 68, fill=color, outline="")
    pattern.create_text(168, 80, text="CAMERA WALL BROADCASTING SERVICE", fill=TEXT, font=(FONT, 9, "bold"))
    pattern.bind("<Button-1>", lambda event: pattern.destroy())
    return pattern


def theme(root):
    root.configure(bg=BG)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", font=(FONT, 10), foreground=TEXT, background=BG)
    style.configure("TButton", background=PANEL, bordercolor=BORDER, lightcolor=PANEL,
                    darkcolor=PANEL, padding=(10, 6))
    style.map("TButton", background=[("active", "#303c4b"), ("pressed", "#38485b")])
    style.configure("Tile.TButton", padding=(7, 4))
    style.configure("Accent.TButton", foreground=SCREEN, background=ACCENT,
                    bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT)
    style.map("Accent.TButton", background=[("active", "#c4b7ff"), ("pressed", "#b8a8fa")])
    style.map("TCheckbutton", background=[("active", BG)])
    style.configure("TEntry", fieldbackground=SCREEN, foreground=TEXT,
                    insertcolor=TEXT, bordercolor=BORDER, padding=6)
    style.configure("TSpinbox", fieldbackground=SCREEN, foreground=TEXT, background=PANEL,
                    insertcolor=TEXT, arrowcolor=TEXT, bordercolor=BORDER,
                    lightcolor=PANEL, darkcolor=PANEL, selectbackground="#373354",
                    selectforeground=TEXT, padding=(5, 3))
    style.map("TSpinbox", fieldbackground=[("disabled", PANEL), ("readonly", SCREEN),
                                           ("focus", SCREEN), ("!disabled", SCREEN)],
              foreground=[("disabled", MUTED), ("!disabled", TEXT)],
              arrowcolor=[("disabled", MUTED), ("!disabled", TEXT)],
              selectbackground=[("focus", "#373354"), ("!focus", "#373354")],
              selectforeground=[("!disabled", TEXT)])
    style.configure("TCombobox", fieldbackground=PANEL, foreground=TEXT, background=PANEL,
                    arrowcolor=TEXT, bordercolor=BORDER, padding=4)
    style.map("TCombobox", fieldbackground=[("readonly", PANEL)],
              foreground=[("readonly", TEXT)], selectbackground=[("readonly", PANEL)],
              selectforeground=[("readonly", TEXT)])
    style.configure("Treeview", background=SCREEN, fieldbackground=SCREEN,
                    foreground=TEXT, bordercolor=BORDER, rowheight=27)
    style.configure("Treeview.Heading", background=PANEL, foreground=TEXT)
    style.map("Treeview", background=[("selected", "#373354")],
              foreground=[("selected", TEXT)])
    style.map("CameraList.Treeview", foreground=[("disabled", MUTED)])
    style.configure("Vertical.TScrollbar", background=PANEL, troughcolor=BG,
                    bordercolor=BG, arrowcolor=MUTED)
    root.option_add("*TCombobox*Listbox.background", PANEL)
    root.option_add("*TCombobox*Listbox.foreground", TEXT)
    root.option_add("*TCombobox*Listbox.selectBackground", "#373354")
    root.option_add("*TCombobox*Listbox.selectForeground", TEXT)


class SidebarPanel(tk.Frame):
    def __init__(self, wall, title):
        super().__init__(wall.sidebar_overlay_view, bg=BG, padx=14, pady=12)
        self.wall = wall
        self.callbacks = set()
        label(self, title, size=15, bold=True, wraplength=415, justify="left").pack(anchor="w", pady=(0, 10))
        wall.open_sidebar_panel(self)

    def call_later(self, delay, callback):
        def run():
            self.callbacks.discard(timer)
            callback()

        timer = self.after(delay, run)
        self.callbacks.add(timer)

    def destroy(self):
        for timer in self.callbacks:
            self.after_cancel(timer)
        self.callbacks.clear()
        super().destroy()
        if self.wall.sidebar_panel is self:
            self.wall.sidebar_panel = None
            self.wall.sidebar_overlay.place_forget()
            self.wall.sidebar_toggle.focus_set()


class CameraDialog(SidebarPanel):
    def __init__(self, wall, camera=None):
        super().__init__(wall, "Edit camera" if camera else "Add camera")
        self.camera = camera
        self.kind = tk.StringVar(value=camera.kind if camera else TAPO)
        self.name = tk.StringVar(value=camera.name if camera else "")
        self.address = tk.StringVar(value=camera.address if camera else "")
        self.profile = tk.StringVar(value=camera.profile if camera else "")
        self.username = tk.StringVar(value=camera.username if camera else "")
        self.password = tk.StringVar(value=wall.passwords.get(camera.id, "") if camera else "")
        self.error = tk.StringVar()
        self.sharpen = tk.BooleanVar(value=bool(camera and camera.sharpen))
        self.denoise = tk.BooleanVar(value=bool(camera and camera.denoise))
        self.motion = tk.BooleanVar(value=bool(camera and camera.motion_recording))
        self.sensitivity = tk.StringVar(value=camera.motion_sensitivity if camera else "Normal")
        self.group = tk.StringVar(value=camera.group if camera and camera.group else AUTOMATIC_GROUP)
        self.remember = tk.BooleanVar(value=bool(camera and camera.id in wall.remembered))

        box = tk.Frame(self, bg=BG)
        box.pack(fill="both", expand=True)
        box.grid_columnconfigure(1, weight=1)
        name_entry = self.entry(box, 1, "Display name", self.name)
        label(box, "Camera type").grid(row=2, column=0, sticky="w")
        kinds = ttk.Combobox(box, textvariable=self.kind, values=(TAPO, CREALITY, FLASHFORGE, ANDROID, CUSTOM),
                             state="readonly")
        kinds.grid(row=2, column=1, sticky="ew", pady=4)
        kinds.bind("<<ComboboxSelected>>", self.update_kind)
        self.address_label = label(box, "Address")
        self.address_label.grid(row=3, column=0, sticky="w")
        ttk.Entry(box, textvariable=self.address).grid(row=3, column=1, sticky="ew", pady=4)
        self.profile_label = label(box, "Stream")
        self.profile_label.grid(row=4, column=0, sticky="w")
        self.profiles = ttk.Combobox(box, textvariable=self.profile, state="readonly")
        self.profiles.grid(row=4, column=1, sticky="ew", pady=4)
        self.profiles.bind("<<ComboboxSelected>>", self.update_help)
        self.entry(box, 5, "Username", self.username)
        self.entry(box, 6, "Password", self.password, show="●")
        if wall.credential_store:
            ttk.Checkbutton(box, text="Remember password", variable=self.remember).grid(
                row=7, column=1, sticky="w", pady=(4, 0)
            )
        label(box, "Video filters").grid(row=8, column=0, sticky="w", pady=(8, 0))
        filters = tk.Frame(box, bg=BG)
        filters.grid(row=8, column=1, sticky="w", pady=(8, 0))
        ttk.Checkbutton(filters, text="Sharpen", variable=self.sharpen).pack(side="left")
        ttk.Checkbutton(filters, text="Denoise", variable=self.denoise).pack(side="left", padx=(14, 0))
        label(box, "Group").grid(row=9, column=0, sticky="w", pady=(8, 0))
        group = ttk.Combobox(box, textvariable=self.group,
                             values=(AUTOMATIC_GROUP, *wall.group_names(include_custom=False)[1:]))
        group.grid(row=9, column=1, sticky="ew", pady=(8, 0))
        recording = tk.Frame(box, bg=BG)
        recording.grid(row=10, column=1, sticky="w", pady=(8, 0))
        ttk.Checkbutton(recording, text="Record on motion", variable=self.motion).pack(side="left")
        ttk.Combobox(recording, textvariable=self.sensitivity, values=tuple(SENSITIVITY),
                     state="readonly", width=8).pack(side="left", padx=(10, 4))
        label(recording, "sensitivity", color=MUTED).pack(side="left")
        self.help = label(box, color=MUTED, wraplength=410, justify="left")
        self.help.grid(row=11, columnspan=2, sticky="w", pady=(10, 3))
        label(box, color=WARN, textvariable=self.error, wraplength=410,
              justify="left").grid(row=12, columnspan=2, sticky="w", pady=(0, 8))
        buttons = tk.Frame(box, bg=BG)
        buttons.grid(row=13, columnspan=2, sticky="e")
        if camera:
            ttk.Button(buttons, text="Remove", command=self.remove).pack(side="left", padx=(0, 16))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Save camera", style="Accent.TButton",
                   command=self.submit).pack(side="left")
        self.update_kind()
        for field in box.winfo_children():
            if isinstance(field, ttk.Entry) and not isinstance(field, ttk.Combobox):
                field.bind("<Return>", lambda event: self.submit())
        name_entry.focus_set()

    @staticmethod
    def entry(box, row, title, variable, **options):
        label(box, title).grid(row=row, column=0, sticky="w", padx=(0, 14))
        entry = ttk.Entry(box, textvariable=variable, **options)
        entry.grid(row=row, column=1, sticky="ew", pady=4)
        return entry

    def update_kind(self, event=None):
        kind = self.kind.get()
        if event is not None:
            self.username.set("")
            self.password.set("")
            self.error.set("")
            self.remember.set(False)
        profiles = PROFILES.get(kind)
        address_label = {CUSTOM: "Stream URL", ANDROID: "Phone address"}
        self.address_label.configure(text=address_label.get(kind, "IP or hostname"))
        if profiles:
            self.profiles.configure(values=tuple(profiles))
            if self.profile.get() not in profiles:
                self.profile.set(next(iter(profiles)))
            self.profiles.grid()
            self.profile_label.grid()
        else:
            self.profiles.grid_remove()
            self.profile_label.grid_remove()
        self.update_help()

    def update_help(self, event=None):
        kind = self.kind.get()
        hints = {
            TAPO: "Use the Camera Account from Tapo’s Advanced Settings.",
            CREALITY: "Try the direct camera profile first. Leave credentials blank unless your stream requires them.",
            FLASHFORGE: "Enter the printer’s local IP address. Leave credentials blank for the standard camera stream.",
            ANDROID: "Tap Start server in IP Webcam, then enter the address shown on the phone.",
            CUSTOM: "Use a direct RTSP or HTTP(S) video stream. Enter any credentials below the URL field.",
        }
        if kind == CREALITY and self.profile.get() == CREALITY_WEBRTC:
            self.help.configure(text="Place go2rtc.exe next to the launcher. Leave the username and password blank.")
        else:
            self.help.configure(text=hints[kind])

    def submit(self):
        name, address, username = (value.get().strip() for value in
                                   (self.name, self.address, self.username))
        kind, password = self.kind.get(), self.password.get()
        if not name or not address:
            self.error.set("Enter a display name and an address.")
            return
        if (kind == TAPO or username or password) and not (username and password):
            self.error.set("Enter the camera account username and password.")
            return
        group = self.group.get().strip()
        if group.casefold() == ALL_GROUP.casefold() or len(group) > 40:
            self.error.set("Use a group name other than All, up to 40 characters.")
            return
        if any(group.casefold() == name.casefold() for name in self.wall.custom_groups):
            self.error.set("Use Manage groups to add this camera to that custom group.")
            return
        if group.casefold() == AUTOMATIC_GROUP.casefold():
            group = ""
        try:
            camera = Camera(self.camera.id if self.camera else uuid.uuid4().hex,
                            name, kind, address, self.profile.get() if kind in PROFILES else "",
                            username, sharpen=self.sharpen.get(), denoise=self.denoise.get(),
                            motion_recording=self.motion.get(), motion_sensitivity=self.sensitivity.get(),
                            group=group)
            camera.url(password)
        except (ValueError, KeyError) as error:
            self.error.set(str(error))
            return
        if self.wall.update_camera(camera, password, remember=self.remember.get() and bool(password)):
            self.destroy()

    def remove(self):
        if messagebox.askyesno("Remove camera", f"Remove {self.camera.name} from Camera Wall?",
                               parent=self):
            if self.wall.remove_camera(self.camera):
                self.destroy()


def overlay_bounds(width, height, frame_size, minimum_width=0, minimum_height=0):
    """Keep overlays inside the displayed video where there is sufficient room."""
    if min(width, height) <= 1:
        return (0, 0, max(1, width), max(1, height))
    scale = min(width / frame_size[0], height / frame_size[1])
    image_width, image_height = int(frame_size[0] * scale), int(frame_size[1] * scale)
    if image_width < minimum_width or image_height < minimum_height:
        return (0, 0, width, height)
    return ((width - image_width) // 2, (height - image_height) // 2, image_width, image_height)


HOLIDAY_TRIM_TAG = "holiday-trim"


def draw_holiday_trim(canvas, theme):
    """Draw static ornaments along the canvas edges, independently of the video."""
    canvas.delete(HOLIDAY_TRIM_TAG)
    width, height = canvas.winfo_width(), canvas.winfo_height()
    if theme is None or width < 84 or height < 60:
        return
    canvas.create_rectangle(1, 1, width - 2, height - 2, outline=HOLIDAY_THEMES[theme][1],
                            tags=HOLIDAY_TRIM_TAG)
    top, bottom = 6, height - 7
    across = range(20, width - 14, max(32, width // 18))
    down = range(21, height - 14, max(32, height // 15))

    def mark(shape, x, y, color, *points):
        coords = [value + (y if index % 2 else x) for index, value in enumerate(points)]
        shape(coords, fill=color, outline="", tags=HOLIDAY_TRIM_TAG)

    oval, polygon = canvas.create_oval, canvas.create_polygon

    if theme == "christmas":
        colors = ("#fa696c", "#ffda83", "#69d6a5", "#78bfff")
        bulbs = [(x, edge) for edge in (top, bottom) for x in across]
        bulbs += [(edge, y) for edge in (top, width - 7) for y in down]
        for i, (x, y) in enumerate(bulbs):
            mark(oval, x, y, colors[i % len(colors)], -3, -3, 3, 4)
            mark(oval, x, y, "#fff5cf", -1, -2, 1, 0)
    elif theme == "thanksgiving":
        leaves = ("#b8734b", "#e38a49", "#f1c56c")
        for i, x in enumerate(across):
            mark(polygon, x, top + 2, leaves[i % len(leaves)], -6, 1, -2, -5, 6, -4, 3, 2, -3, 5)
            mark(polygon, x, bottom - 2, leaves[(i + 1) % len(leaves)], -5, -4, 1, -3, 6, 3, 0, 5, -4, 2)
        x = width // 2
        for dx, color in zip((-8, -4, 0, 4, 8), (*leaves, leaves[1], leaves[0])):
            mark(oval, x + dx, bottom - 5, color, -4, -9, 4, 3)
        mark(oval, x, bottom, "#814a38", -6, -6, 7, 5)
        mark(oval, x + 3, bottom - 4, "#ad7653", -3, -3, 3, 3)
        mark(polygon, x + 7, bottom - 4, "#f1c56c", -2, -2, 3, 0, -2, 2)
    elif theme == "easter":
        dyes = ("#f3abc9", "#a9d5f4", "#e9cd84", "#9edcb4", "#bdabed")
        for i, x in enumerate(across):
            mark(oval, x, bottom - 1, dyes[i % len(dyes)], -4, -6, 4, 5)
            mark(oval, x, bottom - 1, "#f7eee4", -2, -1, 0, 1)
        for x in (width // 3, 2 * width // 3):
            for dx in (-3, 3):
                mark(oval, x + dx, top + 1, "#f2e4d9", -2, -5, 2, 5)
                mark(oval, x + dx, top + 1, "#e5a7bc", -1, -3, 1, 3)
            mark(oval, x, top + 8, "#f2e4d9", -6, -5, 6, 5)
            mark(oval, x, top + 9, "#c8869e", -1, -1, 1, 1)
    elif theme == "july_fourth":
        colors = ("#f87982", "#f6eddc", "#7da9f5")
        for i, (x, y) in enumerate(((width // 4, top + 3), (width // 2, bottom - 3),
                                    (3 * width // 4, top + 3))):
            for dx, dy in ((0, 8), (6, 6), (8, 0), (6, -6), (0, -8), (-6, -6), (-8, 0), (-6, 6)):
                color = colors[i]
                canvas.create_line(x + dx / 2, y + dy / 2, x + dx, y + dy,
                                   fill=color, width=2, tags=HOLIDAY_TRIM_TAG)
            mark(oval, x, y, colors[(i + 1) % len(colors)], -2, -2, 2, 2)
    elif theme == "cinco_de_mayo":
        colors = ("#ed757e", "#e8bb57", "#4fc5a8", "#ba85d7", "#639fe7")
        for i, x in enumerate(across):
            mark(polygon, x, top + 2, colors[i % len(colors)], -8, -5, 8, -5, 8, 5,
                 5, 3, 2, 5, 0, 3, -2, 5, -5, 3, -8, 5)
            for dx in (-4, 0, 4):
                mark(oval, x + dx, top + 2, SCREEN, -1, -2, 1, 0)
    elif theme == "halloween":
        for x in (width // 4, 3 * width // 4):
            mark(oval, x, bottom - 1, "#dc702e", -8, -5, 8, 6)
            mark(oval, x, bottom - 1, "#f4a04d", -5, -5, 5, 6)
            mark(polygon, x, bottom - 1, "#93775b", -1, -4, -2, -8, 2, -8, 2, -4)
        for x in (width // 3, 2 * width // 3):
            mark(polygon, x, top + 4, "#a88bc8", -10, -4, -4, -1, -2, -4, 0, -1,
                 2, -4, 4, -1, 10, -4, 7, 3, 3, 1, 0, 5, -3, 1, -7, 3)
    elif theme == "new_year":
        colors = ("#edc87a", "#dbe0e9", "#b38abe")
        for i, x in enumerate(across):
            for y in (top + i % 3, bottom - i % 3):
                mark(polygon, x, y, colors[i % len(colors)], -2, -4, 2, -3, 1, 3, -3, 2)
                mark(oval, x + 8, y, colors[(i + 1) % len(colors)], -1, -1, 1, 1)
    elif theme == "valentines":
        for x, y in ((top + 5, top + 2), (width - 12, top + 2),
                     (top + 5, bottom - 2), (width - 12, bottom - 2)):
            mark(oval, x - 2, y, "#f497b4", -3, -3, 3, 3)
            mark(oval, x + 2, y, "#f497b4", -3, -3, 3, 3)
            mark(polygon, x, y, "#f497b4", -5, 1, 5, 1, 0, 6)


class Tile:
    def __init__(self, wall, parent, camera):
        self.wall, self.camera = wall, camera
        self.image = None
        self.render_key = None
        self.state = None
        self.overlay_frame_size = GRID_SIZE
        self.frame = tk.Frame(parent, bg=SCREEN, highlightthickness=0, bd=0)
        # Only the canvas participates in layout; the labels and buttons float
        # above it so they do not reserve video height.
        self.screen = tk.Canvas(self.frame, bg=SCREEN, highlightthickness=0, height=180,
                                cursor="hand2", takefocus=True)
        self.screen.pack(fill="x")
        self.picture = self.screen.create_image(0, 0, anchor="center")
        self.notice = self.screen.create_text(0, 0, text="", fill=MUTED,
                                              font=(FONT, 10), justify="center")
        self.title = label(self.screen, camera.name, bg=PANEL, size=11, bold=True,
                           anchor="w", justify="left", padx=7, pady=4)
        self.title_font = tkfont.Font(font=self.title.cget("font"))
        self.info = tk.Frame(self.screen, bg=PANEL, padx=6, pady=3)
        self.status = label(self.info, "", bg=PANEL, color=MUTED, size=9, bold=True)
        self.status.pack(side="right", padx=(5, 0))
        self.record_status = label(self.info, bg=PANEL, color=WARN, size=9, bold=True)
        self.record_status.pack(side="right")
        self.bandwidth = label(self.info, bg=PANEL, color=MUTED, size=9)
        if camera.kind != DEMO:
            self.bandwidth.pack(side="right", padx=(3, 5))
        for widget in (self.screen, self.title, self.info, self.status, self.record_status, self.bandwidth):
            widget.bind("<Button-1>", lambda event: wall.toggle_focus(camera.id))
        for event in ("<Return>", "<space>"):
            self.screen.bind(event, lambda event: wall.toggle_focus(camera.id))
        self.controls = tk.Frame(self.screen, bg=PANEL, padx=2, pady=2)
        self.pan_tilt_panel = None
        self.type_name = {TAPO: "Tapo", CREALITY: "Creality", FLASHFORGE: "FlashForge",
                          ANDROID: "Android"}.get(camera.kind, camera.kind)
        self.bottom_label = label(self.screen, self.type_name, bg=PANEL, color=MUTED,
                                  size=9, padx=6, pady=3)
        self.bottom_label.bind("<Button-1>", lambda event: wall.toggle_focus(camera.id))
        self.control_buttons = []
        if camera.kind != DEMO:
            self.retry_button = ttk.Button(self.controls, text="Retry", style="Tile.TButton",
                                           command=lambda: wall.reconnect(camera))
            edit_button = ttk.Button(self.controls, text="Edit", style="Tile.TButton",
                                     command=lambda: CameraDialog(wall, camera))
            recordings_button = ttk.Button(self.controls, text="Recordings", style="Tile.TButton",
                                           command=lambda: wall.show_recordings(camera))
            self.control_buttons = [recordings_button, edit_button, self.retry_button]
        self.compact_controls = None
        self.controls_visible = False
        self.keyboard_controls = False
        self.hide_controls_job = None
        for widget in (self.screen, self.title, self.info, self.status, self.record_status,
                       self.bandwidth, self.bottom_label, self.controls, *self.control_buttons):
            widget.bind("<Enter>", self.show_controls, add="+")
            widget.bind("<Leave>", self.defer_hide_controls, add="+")
        for widget in (self.screen, *self.control_buttons):
            widget.bind("<FocusIn>", self.show_controls, add="+")
            widget.bind("<FocusOut>", self.defer_hide_controls, add="+")
        self.frame.bind("<Destroy>", self.cancel_hide_controls, add="+")
        for widget in (self.screen, self.info, self.controls):
            widget.bind("<Configure>", self.position_overlays, add="+")
        self.screen.bind("<Configure>", self.position_preview, add="+")

    def cancel_hide_controls(self, event=None):
        if self.hide_controls_job is not None:
            try:
                self.frame.after_cancel(self.hide_controls_job)
            except tk.TclError:
                pass
            self.hide_controls_job = None

    def show_controls(self, event=None):
        self.cancel_hide_controls()
        if event is not None and event.type == tk.EventType.FocusIn:
            pointer = self.frame.winfo_containing(*self.frame.winfo_pointerxy())
            self.keyboard_controls = pointer is None or not str(pointer).startswith(str(self.frame) + ".")
        elif event is not None and event.type == tk.EventType.Enter:
            self.keyboard_controls = False
        if self.control_buttons:
            self.controls_visible = True
            self.position_overlays()

    def defer_hide_controls(self, event=None):
        self.cancel_hide_controls()
        if self.control_buttons:
            self.hide_controls_job = self.frame.after(650, self.hide_controls_if_idle)

    def hide_controls_if_idle(self):
        self.hide_controls_job = None
        if not self.frame.winfo_exists():
            return
        x, y = self.frame.winfo_pointerxy()
        pointer = self.frame.winfo_containing(x, y)
        focused = self.frame.focus_get()
        inside = lambda widget: widget is not None and (
            widget is self.frame or str(widget).startswith(str(self.frame) + "."))
        # Keep controls accessible for keyboard users while focus remains on
        # the video or an action. Moving between overlay widgets is not a leave.
        if inside(pointer) or (self.keyboard_controls and inside(focused)):
            return
        self.controls_visible = False
        self.controls.place_forget()

    def arrange_controls(self, width):
        compact = len(self.control_buttons) > 1 and width < 300
        if compact != self.compact_controls:
            for index, button in enumerate(self.control_buttons):
                row, column = divmod(index, 2) if compact else (0, index)
                button.grid(row=row, column=column, padx=2,
                            pady=(2 if row else 0, 0), sticky="ew")
            self.compact_controls = compact

    def show_pan_tilt(self, *, busy=False, error=""):
        if self.pan_tilt_panel is None:
            self.pan_tilt_panel = panel = tk.Frame(self.screen, bg=PANEL, padx=3, pady=3)
            self.pan_tilt_buttons = []
            for column, direction in enumerate(("left", "up", "down", "right")):
                button = ttk.Button(panel, text=direction.capitalize(), style="Tile.TButton",
                                    command=lambda step=direction: self.wall.move_camera(self, step))
                button.grid(row=0, column=column, padx=2, sticky="ew")
                self.pan_tilt_buttons.append(button)
            self.pan_tilt_error = label(panel, bg=PANEL, color=WARN, size=9)
            self.pan_tilt_error.grid(row=1, columnspan=4, pady=(2, 0))
            panel.bind("<Configure>", self.position_overlays, add="+")
        for button in self.pan_tilt_buttons:
            button.configure(state="disabled" if busy else "normal")
        self.pan_tilt_error.configure(text=error)
        if error:
            self.pan_tilt_error.grid()
        else:
            self.pan_tilt_error.grid_remove()
        self.position_overlays()

    def position_overlays(self, event=None):
        width, height = self.screen.winfo_width(), self.screen.winfo_height()
        if min(width, height) <= 1:
            return
        self.arrange_controls(width)
        info_width = self.info.winfo_reqwidth()
        controls_width = self.controls.winfo_reqwidth() if self.control_buttons else 0
        controls_height = self.controls.winfo_reqheight() if self.control_buttons else 0
        show_pan_tilt = (self.pan_tilt_panel is not None and self.wall.pan_tilt_tile is self
                         and self.wall.pan_tilt is not None and self.wall.focused == self.camera.id)
        pan_tilt_width = self.pan_tilt_panel.winfo_reqwidth() if show_pan_tilt else 0
        pan_tilt_height = self.pan_tilt_panel.winfo_reqheight() + 5 if show_pan_tilt else 0
        left, top, view_width, view_height = overlay_bounds(
            width, height, self.overlay_frame_size,
            max(info_width + 85, controls_width + 12, pan_tilt_width + 12),
            controls_height + pan_tilt_height + 45)
        inset = 5
        right = left + view_width - inset
        bottom = top + view_height - inset
        title_space = max(1, view_width - info_width - inset * 3)
        stacked = title_space < 85
        available = max(1, view_width - inset * 2 if stacked else title_space)
        name = self.camera.name
        # Ellipsize long names rather than wrapping over the video and buttons.
        while name and self.title_font.measure(name + ("…" if name != self.camera.name else "")) + 14 > available:
            name = name[:-1]
        if name != self.camera.name:
            name += "…"
        self.title.configure(text=name, wraplength=0)
        title_width = min(available, self.title_font.measure(name) + 14)
        self.title.place(x=left + inset, y=top + inset, width=max(1, title_width))
        info_y = top + inset + (self.title.winfo_reqheight() + 2 if stacked else 0)
        self.info.place(x=right, y=info_y, anchor="ne")
        if self.control_buttons and self.controls_visible:
            self.controls.place(x=right, y=bottom, anchor="se")
        else:
            self.controls.place_forget()
        if show_pan_tilt:
            self.pan_tilt_panel.place(x=left + view_width // 2, y=bottom - controls_height - 5, anchor="s")
        elif self.pan_tilt_panel is not None:
            self.pan_tilt_panel.place_forget()
        if view_width >= controls_width + self.bottom_label.winfo_reqwidth() + 3 * inset:
            self.bottom_label.place(x=left + inset, y=bottom, anchor="sw")
        else:
            self.bottom_label.place_forget()

    def position_preview(self, event):
        self.screen.coords(self.notice, event.width / 2, event.height / 2)
        self.screen.coords(self.picture, event.width / 2, event.height / 2)
        self.screen.itemconfigure(self.notice, width=max(40, event.width - 30))
        if self.wall.active_holiday is not None:
            self.update_holiday_trim()

    def update_holiday_trim(self):
        draw_holiday_trim(self.screen, self.wall.active_holiday)
        self.screen.tag_raise(HOLIDAY_TRIM_TAG, self.picture)

    def paint(self, status, detail, sequence, pixels, frame_size=GRID_SIZE, recorder=None,
              video_bitrate=None):
        if video_bitrate is None:
            bandwidth = ""
        elif video_bitrate >= 1_000_000:
            bandwidth = f"{video_bitrate / 1_000_000:.1f} Mb/s"
        else:
            bandwidth = f"{video_bitrate / 1000:.0f} kb/s"
        overlay_changed = self.overlay_frame_size != frame_size
        self.overlay_frame_size = frame_size
        if self.bandwidth.cget("text") != bandwidth:
            self.bandwidth.configure(text=bandwidth)
            overlay_changed = True
        recording_error = recorder.error if recorder else ""
        recording = "Record error" if recording_error else "REC" if recorder and recorder.process else ""
        if self.record_status.cget("text") != recording:
            self.record_status.configure(text=recording)
            overlay_changed = True
        detail = detail or recording_error
        if status != self.state:
            shade = {"Live": GOOD, "Demo": ACCENT, "Retrying": WARN,
                     "Unavailable": WARN, "Sign in": WARN}.get(status, MUTED)
            self.status.configure(text=status, fg=shade)
            if self.camera.kind != DEMO:
                self.retry_button.configure(text="Sign in" if status == "Sign in" else "Retry")
            self.state = status
            overlay_changed = True
        if overlay_changed:
            self.position_overlays()
        width, height = self.screen.winfo_width(), self.screen.winfo_height()
        self.screen.itemconfigure(self.notice, text=detail)
        if pixels is None:
            if self.image is not None:
                self.screen.itemconfigure(self.picture, image="")
                self.image = self.render_key = None
            return
        key = (sequence, frame_size, width, height)
        if key == self.render_key or min(width, height) <= 1:
            return
        frame_width, frame_height = frame_size
        scale = min(width / frame_width, height / frame_height)
        target = (max(1, int(frame_width * scale)), max(1, int(frame_height * scale)))
        image = Image.frombytes("RGB", frame_size, pixels)
        if target != image.size:
            image = image.resize(target, Image.Resampling.BICUBIC)
        prepared = ImageTk.PhotoImage(image, master=self.screen)
        self.screen.itemconfigure(self.picture, image=prepared)
        self.image = prepared
        self.render_key = key


class Wall:
    LAYOUTS = ("Auto", *WINDOW_FIT_LAYOUTS, "1 column", "2 columns", "3 columns", "4 columns")
    DEMOS = (
        Camera("demo-tapo", "Tapo demo", DEMO, "tapo"),
        Camera("demo-printer", "Printer demo", DEMO, "printer"),
    )

    def __init__(self, root, start_demo):
        self.root = root
        self.passwords, self.feeds, self.tiles = {}, {}, {}
        self.desktop_fps, self.recording_fps, self.mobile_fps = 10, 10, 30
        self.buffer_desktop = False
        self.prefer_nvenc = False
        self.sidebar_mode = SIDEBAR_OVERLAY
        self.holiday_themes_enabled = False
        self.enabled_holidays = set()
        self.holiday_day = None
        self.active_holiday = None
        try:
            performance = json.loads(PERFORMANCE_PATH.read_text(encoding="utf-8"))
            self.prefer_nvenc = performance.get("prefer_nvenc") is True
            self.buffer_desktop = performance.get("buffer_desktop") is True
            if performance.get("sidebar_mode") in SIDEBAR_MODES:
                self.sidebar_mode = performance["sidebar_mode"]
            holiday_settings = performance.get("holiday_themes")
            if isinstance(holiday_settings, dict):
                self.holiday_themes_enabled = holiday_settings.get("enabled") is True
                selected = holiday_settings.get("selected")
                if isinstance(selected, list):
                    self.enabled_holidays = {theme for theme in HOLIDAY_THEMES if theme in selected}
            for name in ("desktop_fps", "recording_fps", "mobile_fps"):
                value = performance.get(name)
                if type(value) is int and value in DESKTOP_FRAME_RATES:
                    setattr(self, name, value)
        except (OSError, ValueError, AttributeError):
            pass
        self.mobile_viewer = None
        self.mobile_enabled = False
        self.mobile_login = ""
        self.mobile_autostart = False
        self.mobile_status = ""
        self.mobile_results = SimpleQueue()
        try:
            config = json.loads(MOBILE_PATH.read_text(encoding="utf-8"))
            self.mobile_login = str(config.get("login", "")).strip()
            self.mobile_enabled = config.get("enabled") is True and bool(self.mobile_login)
            self.mobile_autostart = config.get("autostart") is True
        except (OSError, ValueError, AttributeError):
            pass
        self.focused = None
        self.pan_tilt_tile = self.pan_tilt = None
        self.pan_tilt_busy = self.pan_tilt_checked = False
        self.pan_tilt_results = SimpleQueue()
        self.pending_update = None
        self.update_busy = False
        self.startup_update_timer = None
        self.sidebar_panel = None
        self.sidebar_animation = None
        self.sidebar_target_width = 0
        self.column_fit = None
        self.grid_columns = 0
        self.tick_id = None
        self.demo = start_demo
        self.egg_keys = ""
        self.egg_tile = None
        self.receiving_video = set()
        self.layout_page = 0
        self.cycle_index = 0
        self.cycle_deadline = None
        self.layout_bar_state = None
        self.fit_dividers = {}
        self.fit_drag = None
        self.group_layouts = load_group_layouts()
        self.read_error = None
        try:
            (self.cameras, layout, self.ffmpeg_path, self.recording_folder, group,
             self.retention_days, self.custom_groups, self.hide_offline_groups,
             self.main_camera_id, self.cycle_seconds) = load_settings()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            self.cameras, layout, self.ffmpeg_path = [], "Auto", ""
            self.recording_folder, group = str(DEFAULT_RECORDING_FOLDER), ALL_GROUP
            self.retention_days = 0
            self.custom_groups = {}
            self.hide_offline_groups = set()
            self.main_camera_id, self.cycle_seconds = "", DEFAULT_CYCLE_SECONDS
            self.read_error = (
                f"Camera Wall could not read its settings. To preserve the existing file, "
                f"changes will last for this session.\n\n{CONFIG_PATH}\n\n{error}"
            )
        self.credential_store = None if self.read_error else CredentialStore.open()
        self.remembered = set()
        credential_read_failed = False
        if self.credential_store:
            for camera in self.cameras:
                if not camera.username:
                    continue
                try:
                    password = self.credential_store.password_for(camera)
                except (OSError, ValueError, TypeError):
                    credential_read_failed = True
                    continue
                if password:
                    self.passwords[camera.id] = password
                    self.remembered.add(camera.id)
        self.default_layout = layout
        self.default_main_camera = self.main_camera_id
        self.group = tk.StringVar(value=ALL_GROUP if start_demo else group)
        initial_profile = self.group_layouts.get(self.group.get().casefold(), {})
        initial_layout = initial_profile.get("layout", layout)
        self.layout = tk.StringVar(value=initial_layout if initial_layout in self.LAYOUTS else layout)
        self.main_camera_id = initial_profile.get("main", self.main_camera_id)

        self.stopping_feeds = set()
        root.title(f"Camera Wall {CURRENT_VERSION}")
        root.minsize(*MIN_WINDOW_SIZE)
        size, self.window_maximized, self.sidebar_collapsed = load_window_settings()
        width = max(MIN_WINDOW_SIZE[0], min(size[0], root.winfo_screenwidth()))
        height = max(MIN_WINDOW_SIZE[1], min(size[1], root.winfo_screenheight()))
        self.window_size = (width, height)
        root.geometry(f"{width}x{height}")
        if self.window_maximized and os.name == "nt":
            root.state("zoomed")
        theme(root)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self.sidebar_space = tk.Frame(root, bg=PANEL, width=1)
        self.sidebar_space.pack(side="left", fill="y")
        sidebar = self.sidebar = tk.Frame(root, bg=PANEL, padx=10, pady=10)
        sidebar_header = tk.Frame(sidebar, bg=PANEL)
        sidebar_header.pack(fill="x", pady=(0, 8))
        icon = ImageTk.PhotoImage(camera_wall_logo().resize((42, 42), Image.Resampling.LANCZOS), master=root)
        logo = tk.Label(sidebar_header, image=icon, bg=PANEL, borderwidth=0)
        logo.image = icon
        logo.pack(side="left")
        self.sidebar_toggle = ttk.Button(sidebar_header, command=self.toggle_sidebar)
        self.sidebar_toggle.pack(side="right")
        after_clicks(logo, 5, lambda: self.show_egg_tile("robot"))
        self.sidebar_body = tk.Frame(sidebar, bg=PANEL)
        self.sidebar_body.pack(fill="both", expand=True)
        self.sidebar_view = tk.Canvas(self.sidebar_body, width=1, height=1, bg=PANEL,
                                     highlightthickness=0, yscrollincrement=28)
        sidebar_scroll = ttk.Scrollbar(self.sidebar_body, orient="vertical", command=self.sidebar_view.yview)
        self.sidebar_chrome_width = 2 * int(sidebar.cget("padx")) + sidebar_scroll.winfo_reqwidth()
        self.sidebar_view.configure(yscrollcommand=sidebar_scroll.set)
        sidebar_scroll.pack(side="right", fill="y")
        self.sidebar_view.pack(side="left", fill="both", expand=True)
        menu = self.sidebar_menu = tk.Frame(self.sidebar_view, bg=PANEL, padx=4)
        self.sidebar_window = self.sidebar_view.create_window(0, 0, anchor="nw", window=menu)
        self.sidebar_view.bind("<Configure>", self.resize_sidebar_content)
        menu.bind("<Configure>", self.resize_sidebar_content)
        self.summary = label(menu, color=MUTED, bg=PANEL)
        self.add_camera_button = ttk.Button(menu, text="Add camera", style="Accent.TButton",
                                            command=lambda: CameraDialog(self))
        self.add_camera_button.pack(fill="x", pady=2)
        label(menu, "Cameras", color=MUTED, bg=PANEL).pack(anchor="w", pady=(12, 4))
        camera_section = tk.Frame(menu, bg=PANEL)
        camera_section.pack(fill="x")
        self.camera_list = ttk.Treeview(camera_section, show="tree", style="CameraList.Treeview",
                                        selectmode="browse", height=1)
        self.camera_list.column("#0", width=134, stretch=True)
        self.camera_list.tag_configure("Online", foreground=GOOD)
        for status in CAMERA_STATUS_ORDER.keys() - {"Online"}:
            self.camera_list.tag_configure(status, foreground=OFFLINE)
        camera_scroll = ttk.Scrollbar(camera_section, orient="vertical", command=self.camera_list.yview)
        self.camera_list.configure(yscrollcommand=camera_scroll.set)
        self.camera_list.pack(side="left", fill="x", expand=True)
        camera_scroll.pack(side="right", fill="y")
        self.camera_list.bind("<Double-1>", self.edit_listed_camera)
        self.camera_list.bind("<Return>", self.edit_listed_camera)
        self.camera_list_rows = None
        label(menu, "Camera group", color=MUTED, bg=PANEL).pack(anchor="w", pady=(12, 4))
        self.group_picker = ttk.Combobox(menu, textvariable=self.group, width=17, state="readonly")
        self.group_picker.pack(fill="x")
        self.group_picker.bind("<<ComboboxSelected>>", self.change_group)
        self.hide_offline = tk.BooleanVar(value=False)
        self.hide_offline_button = ttk.Checkbutton(menu, text="Hide offline cameras", variable=self.hide_offline,
                                                   command=self.change_hide_offline)
        self.manage_groups_button = ttk.Button(menu, text="Manage groups", command=self.manage_groups)
        self.sidebar_layout_label = label(menu, "Layout", color=MUTED, bg=PANEL)
        self.sidebar_layout_label.pack(anchor="w", pady=(8, 4))
        picker = ttk.Combobox(menu, textvariable=self.layout, values=self.LAYOUTS, width=17, state="readonly")
        picker.pack(fill="x", pady=(0, 7))
        picker.bind("<<ComboboxSelected>>", self.change_layout)
        ttk.Button(menu, text="Updates", command=self.updates).pack(fill="x", pady=2)
        ttk.Button(menu, text="Setup", command=self.setup).pack(fill="x", pady=2)
        ttk.Button(menu, text="Report a bug", command=self.report_bug).pack(fill="x", pady=2)
        self.demo_button = ttk.Button(menu, text="Demo", command=self.toggle_demo)
        self.sidebar_overlay = tk.Frame(root, bg=BG, padx=10, pady=10,
                                        highlightbackground=BORDER, highlightthickness=1)
        overlay_header = tk.Frame(self.sidebar_overlay, bg=BG)
        overlay_header.pack(fill="x", pady=(0, 8))
        tk.Label(overlay_header, image=icon, bg=BG, borderwidth=0).pack(side="left")
        self.sidebar_back = ttk.Button(overlay_header, text="Back", command=self.back_or_exit_focus)
        self.sidebar_back.pack(side="right")
        self.sidebar_overlay_view = tk.Canvas(self.sidebar_overlay, width=1, height=1, bg=BG,
                                             highlightthickness=0, yscrollincrement=28)
        overlay_scroll = ttk.Scrollbar(self.sidebar_overlay, orient="vertical",
                                       command=self.sidebar_overlay_view.yview)
        overlay_scroll.pack(side="right", fill="y")
        self.sidebar_overlay_view.configure(yscrollcommand=overlay_scroll.set)
        self.sidebar_overlay_view.pack(side="left", fill="both", expand=True)
        self.sidebar_overlay_window = self.sidebar_overlay_view.create_window(0, 0, anchor="nw")
        self.sidebar_overlay_view.bind("<Configure>", self.resize_sidebar_overlay_content)
        self.update_sidebar(animate=False)
        root.bind("<Configure>", self.track_window_size)
        board = tk.Frame(root, bg=BG, pady=10)
        board.pack(side="left", fill="both", expand=True)
        self.sidebar.lift(board)
        self.layout_bar = tk.Frame(board, bg=BG)
        self.page_label = label(self.layout_bar)
        self.page_back = ttk.Button(self.layout_bar, text="Previous", command=lambda: self.turn_page(-1))
        self.page_next = ttk.Button(self.layout_bar, text="Next", command=lambda: self.turn_page(1))
        self.main_picker = ttk.Combobox(self.layout_bar, width=22, state="readonly")
        self.main_picker.bind("<<ComboboxSelected>>", self.change_main_camera)
        self.main_picker_label = label(self.layout_bar, "Main camera")
        self.fit_hint = label(self.layout_bar, "Drag dividers to resize", color=MUTED)
        self.fit_reset = ttk.Button(self.layout_bar, text="Reset sizes", command=self.reset_group_sizes)
        self.cycle_picker_label = label(self.layout_bar, "Seconds per camera")
        self.cycle_value = tk.StringVar(value=str(self.cycle_seconds))
        self.cycle_picker = ttk.Spinbox(self.layout_bar, from_=1, to=3600, width=5,
                                       textvariable=self.cycle_value, command=self.change_cycle_seconds)
        self.cycle_picker.bind("<Return>", self.change_cycle_seconds)
        self.cycle_picker.bind("<FocusOut>", self.change_cycle_seconds)
        self.wall = tk.Canvas(board, bg=BG, highlightthickness=0, bd=0)
        scroll = ttk.Scrollbar(board, orient="vertical", command=self.wall.yview)
        self.wall.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y", padx=(0, 8), pady=(0, 12))
        self.wall.pack(side="left", fill="both", expand=True, padx=(14, 0), pady=(0, 12))
        self.content = tk.Frame(self.wall, bg=BG)
        self.canvas_window = self.wall.create_window(0, 0, anchor="nw", window=self.content)
        self.content.bind("<Configure>", self.set_scroll_region)
        self.wall.bind("<Configure>", self.arrange)
        for event_name in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(event_name, self.scroll)
        root.bind("<Escape>", self.back_or_exit_focus)
        root.bind("<KeyPress>", self.demo_egg_key)
        self.configure_mobile()
        self.rebuild()
        self.tick()
        if self.read_error:
            root.after_idle(lambda: messagebox.showwarning("Camera settings", self.read_error))
        if credential_read_failed:
            root.after_idle(lambda: messagebox.showwarning(
                "Saved camera passwords",
                "Some saved passwords could not be read. Use Sign in to re-enter them.",
                parent=root,
            ))

    def get_ffmpeg(self):
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        portable = ROOT / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if portable.is_file():
            return str(portable)
        try:
            from imageio_ffmpeg import get_ffmpeg_exe

            executable = get_ffmpeg_exe()
        except (ImportError, RuntimeError):
            return shutil.which("ffmpeg")
        return shutil.which(executable) or shutil.which("ffmpeg")

    def persist(self, cameras=None, ffmpeg=None, recording_folder=None, retention_days=None,
                custom_groups=None, active_group=None, hide_offline_groups=None):
        if self.read_error:
            return True
        try:
            save_settings(self.cameras if cameras is None else cameras, self.layout.get(),
                          self.ffmpeg_path if ffmpeg is None else ffmpeg,
                          self.recording_folder if recording_folder is None else recording_folder,
                          self.group.get() if active_group is None else active_group,
                          self.retention_days if retention_days is None else retention_days,
                          self.custom_groups if custom_groups is None else custom_groups,
                          self.hide_offline_groups if hide_offline_groups is None else hide_offline_groups,
                          self.main_camera_id, self.cycle_seconds)
        except OSError as error:
            messagebox.showerror("Could not save settings", str(error), parent=self.root)
            return False
        return True

    def clean_expired_clips(self):
        if not self.retention_days or self.demo or self.read_error:
            return
        folder = Path(self.recording_folder)
        cutoff = datetime.now() - timedelta(days=self.retention_days)
        outcome = SimpleQueue()

        def clean():
            try:
                failures = delete_expired_recordings(folder, cutoff)
            except OSError:
                outcome.put("Camera Wall could not scan the motion clips folder.")
            else:
                outcome.put(f"Camera Wall could not delete {failures} expired clips." if failures else "")

        def report():
            try:
                warning = outcome.get_nowait()
            except Empty:
                self.root.after(250, report)
                return
            if warning:
                messagebox.showwarning("Recording cleanup", warning, parent=self.root)

        threading.Thread(target=clean, daemon=True).start()
        self.root.after(250, report)

    def save_camera_changes(self, cameras, camera_id, credential):
        if self.read_error:
            messagebox.showerror("Could not save camera",
                                 "Camera Wall could not load its saved settings. "
                                 "Fix the settings file and reopen Camera Wall before saving cameras.",
                                 parent=self.root)
            return False
        store = self.credential_store
        previous = None
        if store:
            try:
                previous = store.read(camera_id)
                if credential != previous:
                    store.write(camera_id, credential)
            except OSError:
                messagebox.showerror(
                    "Windows Credential Manager",
                    "Camera Wall could not update the saved password. Try again.",
                    parent=self.root,
                )
                return False
        if not self.persist(cameras=cameras):
            if store and credential != previous:
                try:
                    store.write(camera_id, previous)
                except OSError:
                    messagebox.showerror(
                        "Windows Credential Manager",
                        "Camera Wall could not restore the previous saved password. Re-enter it before restarting.",
                        parent=self.root,
                    )
            return False
        if credential is None:
            self.remembered.discard(camera_id)
        else:
            self.remembered.add(camera_id)
        return True

    def update_camera(self, camera, password, remember=False):
        updated = [camera if previous.id == camera.id else previous for previous in self.cameras]
        if camera not in updated:
            updated.append(camera)
        credential = (self.credential_store.for_camera(camera, password)
                      if self.credential_store and remember else None)
        if not self.save_camera_changes(updated, camera.id, credential):
            return False
        self.cameras = updated
        self.passwords[camera.id] = password
        self.stop_feed(camera.id)
        self.rebuild()
        return True

    def remove_camera(self, camera):
        updated = [entry for entry in self.cameras if entry.id != camera.id]
        if not self.save_camera_changes(updated, camera.id, None):
            return False
        self.cameras = updated
        self.passwords.pop(camera.id, None)
        self.stop_feed(camera.id)
        if self.focused == camera.id:
            self.focused = None
        self.rebuild()
        return True

    def stop_feed(self, camera_id):
        feed = self.feeds.pop(camera_id, None)
        if feed:
            feed.close()
            self.stopping_feeds.add(feed)

    def reconcile_feeds(self, cameras):
        # Resizable layouts enlarge the existing frame on the canvas. Changing
        # the decoder size here would interrupt the live stream on each click.
        focus_id = self.focused if self.layout.get() not in RESIZABLE_LAYOUTS else None
        sizes = {camera.id: FOCUS_SIZE if camera.id == focus_id else GRID_SIZE
                 for camera in cameras}
        executable = self.get_ffmpeg()
        rates = {camera.id: max(self.desktop_fps,
                                self.recording_fps if camera.motion_recording else 0,
                                self.mobile_fps if self.mobile_viewer is not None and camera.kind != DEMO else 0)
                 for camera in cameras}
        preview_ids = {camera.id for camera in self.visible_cameras()} if self.buffer_desktop else set()
        for camera_id, feed in list(self.feeds.items()):
            if sizes.get(camera_id) != feed.frame_size or rates.get(camera_id) != feed.fps or not executable:
                self.stop_feed(camera_id)
            else:
                feed.set_preview_rate(self.desktop_fps if camera_id in preview_ids else 0)
        if executable:
            for camera in cameras:
                if camera.id in self.feeds or (camera.username and not self.passwords.get(camera.id)):
                    continue
                feed = Feed(executable, camera, self.passwords.get(camera.id, ""), sizes[camera.id],
                            recording_folder=Path(self.recording_folder), fps=rates[camera.id],
                            recording_fps=self.recording_fps, prefer_nvenc=self.prefer_nvenc)
                feed.set_preview_rate(self.desktop_fps if camera.id in preview_ids else 0)
                self.feeds[camera.id] = feed
                feed.start()

    def reconnect(self, camera):
        if camera.username and not self.passwords.get(camera.id):
            CameraDialog(self, camera)
            return
        if not self.get_ffmpeg():
            self.setup()
            return
        self.stop_feed(camera.id)
        self.reconcile_feeds(self.active_cameras())
        self.tiles[camera.id].render_key = None

    def group_names(self, *, include_custom=True):
        names = {name.casefold(): name for name in (ALL_GROUP, "Security", "Printers")}
        for camera in self.cameras:
            names.setdefault(camera.group_name.casefold(), camera.group_name)
        if include_custom:
            names.update((name.casefold(), name) for name in self.custom_groups)
        return tuple(names.values())

    def update_sidebar(self, *, animate=True):
        self.sidebar_toggle.configure(text="Expand" if self.sidebar_collapsed else "Collapse")
        self.sidebar_view.yview_moveto(0)
        if self.sidebar_collapsed:
            for widget in (self.summary, self.hide_offline_button, self.manage_groups_button, self.demo_button):
                widget.pack_forget()
        else:
            self.summary.pack(before=self.add_camera_button, anchor="w", pady=(0, 6))
            self.hide_offline_button.pack(before=self.sidebar_layout_label, anchor="w", pady=(4, 0))
            self.manage_groups_button.pack(before=self.sidebar_layout_label, fill="x", pady=4)
            self.demo_button.pack(fill="x", pady=2)
        self.resize_sidebar(animate=animate and self.sidebar_mode == SIDEBAR_ANIMATED)
        self.resize_sidebar_content()
        self.camera_list.configure(height=min(len(self.camera_list_rows or (None,)),
                                              3 if self.sidebar_collapsed else 5))

    def resize_sidebar(self, width=None, *, animate=False):
        width = width or max(self.root.winfo_width(), MIN_WINDOW_SIZE[0])
        preferred = SIDEBAR_COMPACT_WIDTH if self.sidebar_collapsed else SIDEBAR_EXPANDED_WIDTH
        target = min(preferred, width - 245)
        if target == self.sidebar_target_width:
            return
        self.sidebar_target_width = target
        was_animating = self.sidebar_animation is not None
        self.cancel_sidebar_animation()
        start_width = int(self.sidebar_view.cget("width"))
        self.resize_sidebar_content()
        if (animate or was_animating) and start_width != target:
            if self.column_fit is not None:
                self.root.after_cancel(self.column_fit)
                self.column_fit = None
            self.sidebar_animation = self.root.after(
                0, self.animate_sidebar, start_width, monotonic()
            )
        else:
            self.set_sidebar_width(target)
            if was_animating:
                self.sidebar_animation = self.root.after_idle(self.finish_sidebar_animation)

    def set_sidebar_width(self, width):
        # Reserve only compact width when the expanded menu sits above the board.
        reserved = SIDEBAR_COMPACT_WIDTH if self.sidebar_mode == SIDEBAR_OVERLAY else width
        self.sidebar_space.configure(width=reserved + self.sidebar_chrome_width)
        self.sidebar.place(x=0, y=0, width=width + self.sidebar_chrome_width, relheight=1)
        self.sidebar_view.configure(width=width)

    def animate_sidebar(self, start_width, started_at):
        progress = min(1.0, (monotonic() - started_at) / SIDEBAR_TRANSITION_SECONDS)
        eased = 1 - (1 - progress) ** 3
        width = round(start_width + (self.sidebar_target_width - start_width) * eased)
        self.set_sidebar_width(width)
        if progress < 1:
            self.sidebar_animation = self.root.after(16, self.animate_sidebar, start_width, started_at)
        else:
            self.sidebar_animation = self.root.after_idle(self.finish_sidebar_animation)

    def finish_sidebar_animation(self):
        self.sidebar_animation = None
        self.arrange()

    def cancel_sidebar_animation(self):
        if self.sidebar_animation is not None:
            self.root.after_cancel(self.sidebar_animation)
            self.sidebar_animation = None

    def resize_sidebar_content(self, event=None):
        # Keep the menu controls at their final size while the sidebar expands.
        width = self.sidebar_target_width
        if float(self.sidebar_view.itemcget(self.sidebar_window, "width")) != width:
            self.sidebar_view.itemconfigure(self.sidebar_window, width=width)
        self.sidebar_view.configure(scrollregion=(0, 0, width, self.sidebar_menu.winfo_reqheight()))

    def resize_sidebar_overlay_content(self, event=None):
        if self.sidebar_panel is None:
            return
        width = self.sidebar_overlay_view.winfo_width()
        if float(self.sidebar_overlay_view.itemcget(self.sidebar_overlay_window, "width")) != width:
            self.sidebar_overlay_view.itemconfigure(self.sidebar_overlay_window, width=width)
        self.sidebar_overlay_view.configure(scrollregion=(0, 0, width, self.sidebar_panel.winfo_reqheight()))

    def place_sidebar_overlay(self, window_width):
        self.sidebar_overlay.place(x=0, y=0, width=min(550, window_width - 220), relheight=1)

    def open_sidebar_panel(self, panel):
        previous, self.sidebar_panel = self.sidebar_panel, panel
        if previous is not None:
            previous.destroy()
        panel.bind("<Configure>", self.resize_sidebar_overlay_content, add="+")
        self.sidebar_overlay_view.itemconfigure(self.sidebar_overlay_window, window=panel)
        self.sidebar_overlay_view.yview_moveto(0)
        self.place_sidebar_overlay(max(self.root.winfo_width(), MIN_WINDOW_SIZE[0]))
        self.sidebar_overlay.lift()
        self.sidebar_back.focus_set()

    def back_or_exit_focus(self, event=None):
        if self.sidebar_panel is not None:
            self.sidebar_panel.destroy()
        elif self.sidebar_mode == SIDEBAR_OVERLAY and not self.sidebar_collapsed:
            self.toggle_sidebar()
        else:
            self.exit_focus()
        return "break"

    def update_camera_list(self, snapshots):
        rows = []
        for camera in self.cameras:
            snapshot = snapshots.get(camera.id)
            if snapshot is not None:
                status, _, _, frame = snapshot
                status = "Online" if status == "Live" and frame is not None else (
                    "Connecting" if status == "Connecting" else "Offline")
            elif camera.username and not self.passwords.get(camera.id):
                status = "Sign in"
            elif camera.id not in self.tiles and not (camera.motion_recording or self.mobile_viewer):
                status = "Paused"
            else:
                status = "Offline"
            rows.append((camera.id, camera.name, status))
        rows.sort(key=lambda row: (CAMERA_STATUS_ORDER[row[2]], row[1].casefold(), row[0]))
        if not rows:
            rows.append(("no-saved-cameras", "No saved cameras", ""))
        if self.camera_list_rows == rows:
            return
        self.camera_list_rows = rows
        listing = self.camera_list
        existing = set(listing.get_children())
        for camera_id in existing - {row[0] for row in rows}:
            listing.delete(camera_id)
        for index, (camera_id, name, status) in enumerate(rows):
            if camera_id in existing:
                listing.item(camera_id, text=name, tags=(status,) if status else ())
                listing.move(camera_id, "", index)
            else:
                listing.insert("", index, iid=camera_id, text=name,
                               tags=(status,) if status else ())
        listing.configure(height=min(len(rows), 3 if self.sidebar_collapsed else 5))

    def edit_listed_camera(self, event):
        camera_id = (self.camera_list.identify_row(event.y) if event.type == tk.EventType.ButtonPress
                     else self.camera_list.focus())
        camera = next((camera for camera in self.cameras if camera.id == camera_id), None)
        if camera is not None:
            CameraDialog(self, camera)
        return "break"

    def toggle_sidebar(self):
        if self.sidebar_panel is not None:
            self.sidebar_panel.destroy()
            return
        self.sidebar_collapsed = not self.sidebar_collapsed
        self.update_sidebar()

    def save_group(self, previous, name, members):
        groups = self.custom_groups.copy()
        groups.pop(previous, None)
        if name:
            reserved = (*self.group_names(include_custom=False), AUTOMATIC_GROUP, "Ungrouped", *groups)
            if len(name) > 40 or any(name.casefold() == item.casefold() for item in reserved):
                raise ValueError("Use a unique group name of up to 40 characters.")
            groups[name] = members
        active = name or (ALL_GROUP if self.group.get() == previous else self.group.get())
        hidden = self.hide_offline_groups.copy()
        if previous.casefold() in hidden:
            hidden.remove(previous.casefold())
            if name:
                hidden.add(name.casefold())
        if not self.persist(custom_groups=groups, active_group=active, hide_offline_groups=hidden):
            return False
        self.custom_groups = groups
        self.hide_offline_groups = hidden
        if previous.casefold() != name.casefold() and previous.casefold() in self.group_layouts:
            profile = self.group_layouts.pop(previous.casefold())
            if name:
                self.group_layouts[name.casefold()] = profile
            self.save_group_layouts()
        self.group.set(active)
        self.focused = None
        self.rebuild()
        self.wall.yview_moveto(0)
        return True

    def manage_groups(self):
        dialog = panel = SidebarPanel(self, "Manage camera groups")
        row = tk.Frame(panel, bg=BG)
        row.pack(fill="x", pady=(8, 12))
        selected = tk.StringVar()
        picker = ttk.Combobox(row, values=tuple(self.custom_groups), textvariable=selected, state="readonly")
        picker.pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="New group", command=lambda: load("")).pack(side="left", padx=(8, 0))
        label(panel, "Group name").pack(anchor="w")
        name = tk.StringVar()
        entry = ttk.Entry(panel, textvariable=name)
        entry.pack(fill="x", pady=(3, 9))
        label(panel, "Click cameras to include them. A camera can be in multiple groups.",
              color=MUTED).pack(anchor="w")
        listing = tk.Frame(panel, bg=BG)
        listing.pack(fill="both", expand=True, pady=(4, 10))
        cameras = tuple(self.cameras)
        members = tk.Listbox(listing, selectmode=tk.MULTIPLE, exportselection=False, height=8,
                             bg=SCREEN, fg=TEXT, selectbackground=ACCENT, selectforeground=SCREEN)
        bar = ttk.Scrollbar(listing, orient="vertical", command=members.yview)
        members.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        members.pack(side="left", fill="both", expand=True)
        for camera in cameras:
            members.insert("end", camera.name)
        buttons = tk.Frame(panel, bg=BG)
        buttons.pack(fill="x")

        def load(group):
            selected.set(group)
            name.set(group)
            members.selection_clear(0, "end")
            assigned = set(self.custom_groups.get(group, ()))
            for index, camera in enumerate(cameras):
                if camera.id in assigned:
                    members.selection_set(index)
            delete_button.configure(state="normal" if group else "disabled")

        def save():
            group = name.get().strip()
            if not group:
                messagebox.showerror("Camera groups", "Enter a group name.", parent=dialog)
                return
            try:
                saved = self.save_group(selected.get(), group, [cameras[i].id for i in members.curselection()])
            except ValueError as error:
                messagebox.showerror("Camera groups", str(error), parent=dialog)
                return
            if saved:
                dialog.destroy()

        def remove():
            group = selected.get()
            if group and messagebox.askyesno("Remove camera group", f"Remove the group “{group}”?", parent=dialog):
                if self.save_group(group, "", []):
                    dialog.destroy()

        delete_button = ttk.Button(buttons, text="Remove group", command=remove)
        delete_button.pack(side="left")
        ttk.Button(buttons, text="Save group", style="Accent.TButton", command=save).pack(side="right")
        picker.bind("<<ComboboxSelected>>", lambda event: load(selected.get()))
        load(self.group.get() if self.group.get() in self.custom_groups else "")
        entry.focus_set()

    def visible_cameras(self):
        selected = self.group.get()
        group = selected.casefold()
        if group == ALL_GROUP.casefold():
            return self.cameras + (list(self.DEMOS) if self.demo else [])
        if selected in self.custom_groups:
            members = set(self.custom_groups[selected])
            return [camera for camera in self.cameras if camera.id in members]
        return [camera for camera in self.cameras if camera.group_name.casefold() == group]

    def active_cameras(self):
        cameras = self.visible_cameras()
        visible_ids = {camera.id for camera in cameras}
        return cameras + [camera for camera in self.cameras
                          if (camera.motion_recording or self.mobile_viewer is not None)
                          and camera.id not in visible_ids]

    def configure_mobile(self):
        if self.mobile_viewer is not None:
            self.mobile_viewer.close()
            self.mobile_viewer = None
        if self.mobile_enabled:
            try:
                icon = BytesIO()
                camera_wall_logo().resize((512, 512), Image.Resampling.LANCZOS).save(icon, format="PNG")
                self.mobile_viewer = MobileViewer(self.mobile_login, icon.getvalue(), self.mobile_fps, self.prefer_nvenc)
                self.mobile_status = "Mobile viewer is running."
                if self.mobile_autostart:
                    viewer = self.mobile_viewer
                    self.mobile_status = "Starting Tailscale…"

                    def connect():
                        self.mobile_results.put((viewer, ensure_tailscale_serve(viewer.closed)))

                    threading.Thread(target=connect, daemon=True).start()
            except (OSError, ValueError):
                self.mobile_status = "Mobile viewer could not start."
                messagebox.showwarning("Mobile access", f"Could not start mobile access on port {MOBILE_PORT}.",
                                       parent=self.root)

    def group_layout_profile(self):
        return self.group_layouts.setdefault(self.group.get().casefold(), {})

    def save_group_layouts(self):
        try:
            atomic_text(LAYOUT_PROFILE_PATH, json.dumps(self.group_layouts, indent=2))
        except OSError as error:
            messagebox.showerror("Group layouts", f"Could not save group layout: {error}", parent=self.root)

    def remember_group_layout(self):
        profile = self.group_layout_profile()
        profile["layout"] = self.layout.get()
        profile["main"] = self.main_camera_id
        self.save_group_layouts()

    def restore_group_layout(self):
        profile = self.group_layout_profile()
        layout = profile.get("layout", self.default_layout)
        self.layout.set(layout if layout in self.LAYOUTS else self.default_layout)
        self.main_camera_id = profile.get("main", self.default_main_camera)

    def reset_group_sizes(self):
        self.group_layout_profile().pop("splits", None)
        self.remember_group_layout()
        self.arrange()

    def clear_fit_dividers(self, used=()):
        for key, divider in self.fit_dividers.items():
            if key not in used:
                divider.place_forget()

    def fit_partition(self, length, count, key, minimum):
        profile = self.group_layout_profile()
        splits = profile.get("splits", {})
        values = splits.get(key, []) if isinstance(splits, dict) else []
        if not isinstance(values, list):
            values = []
        return split_offsets(length, count, values, minimum)

    def divider(self, key, axis, index, offsets, x, y, width, height, used):
        """Keep drag widgets alive across geometry refreshes while the mouse is held."""
        identity = (key, index)
        used.add(identity)
        divider = self.fit_dividers.get(identity)
        if divider is None:
            divider = tk.Frame(self.content, bg=BORDER, cursor="sb_h_double_arrow" if axis == "x" else "sb_v_double_arrow")
            self.fit_dividers[identity] = divider
            divider.bind("<Enter>", lambda event, d=divider: d.configure(bg=ACCENT))
            divider.bind("<Leave>", lambda event, d=divider: d.configure(bg=BORDER))
            divider.bind("<Button-1>", lambda event, d=divider: self.start_fit_drag(event, d))
            divider.bind("<B1-Motion>", self.move_fit_drag)
            divider.bind("<ButtonRelease-1>", self.end_fit_drag)
        divider.fit_meta = (key, axis, index, tuple(offsets))
        divider.place(x=x, y=y, width=max(1, width), height=max(1, height))
        divider.lift()

    def start_fit_drag(self, event, divider):
        key, axis, index, offsets = divider.fit_meta
        self.fit_drag = (key, axis, index, offsets, event.x_root if axis == "x" else event.y_root)
        divider.configure(bg=ACCENT)
        return "break"

    def move_fit_drag(self, event):
        if self.fit_drag is None:
            return "break"
        key, axis, index, offsets, origin = self.fit_drag
        length = offsets[-1]
        if length < 2:
            return "break"
        point = event.x_root if axis == "x" else event.y_root
        minimum = min(230 if axis == "x" else 120, length / (len(offsets) - 1))
        lower, upper = offsets[index - 1] + minimum, offsets[index + 1] - minimum
        boundary = max(lower, min(upper, offsets[index] + point - origin))
        updated = list(offsets[1:-1])
        updated[index - 1] = boundary
        profile = self.group_layout_profile()
        if not isinstance(profile.get("splits"), dict):
            profile["splits"] = {}
        profile["splits"][key] = [value / length for value in updated]
        self.arrange()
        return "break"

    def end_fit_drag(self, event):
        if self.fit_drag is not None:
            self.fit_drag = None
            self.remember_group_layout()
        return "break"

    def rebuild(self):
        groups = self.group_names()
        self.group_picker.configure(values=groups)
        selected = next((group for group in groups if group.casefold() == self.group.get().casefold()),
                        ALL_GROUP)
        self.group.set(selected)
        self.restore_group_layout()
        self.hide_offline.set(selected.casefold() in self.hide_offline_groups)
        cameras = self.visible_cameras()
        self.layout_page = self.cycle_index = 0
        self.cycle_deadline = None
        self.main_camera_choices = ["", *(camera.id for camera in cameras)]
        self.main_picker.configure(
            values=("Automatic", *(f"{i}. {camera.name}" for i, camera in enumerate(cameras, 1)))
        )
        self.main_picker.current(self.main_camera_choices.index(self.main_camera_id)
                                 if self.main_camera_id in self.main_camera_choices else 0)
        if self.focused and not any(camera.id == self.focused for camera in cameras):
            self.focused = None
        self.reconcile_feeds(self.active_cameras())
        self.demo_button.configure(text="Hide demo" if self.demo else "Demo")
        self.fit_drag = None
        self.fit_dividers.clear()
        for child in self.content.winfo_children():
            child.destroy()
        self.tiles = {camera.id: Tile(self, self.content, camera) for camera in cameras}
        snapshots = {camera_id: feed.snapshot() for camera_id, feed in self.feeds.items()}
        self.receiving_video = {camera_id for camera_id, snapshot in snapshots.items()
                                if camera_id in self.tiles and snapshot[3] is not None}
        self.update_camera_list(snapshots)
        self.no_live_notice = label(self.content, "No cameras are receiving video.", color=MUTED)
        if not cameras:
            empty = tk.Frame(self.content, bg=PANEL, padx=22, pady=26,
                             highlightbackground=BORDER, highlightthickness=1)
            empty.grid(row=0, column=0, sticky="ew", padx=6)
            if self.cameras:
                label(empty, "No cameras in this group", bg=PANEL, size=16, bold=True).pack(anchor="w")
                ttk.Button(empty, text="Show all cameras", command=self.show_all).pack(anchor="w", pady=(10, 0))
            else:
                label(empty, "Add your first camera", bg=PANEL, size=16, bold=True).pack(anchor="w")
                label(empty, "Choose Tapo, Creality, Android phone, or a custom stream URL.",
                      color=MUTED, bg=PANEL).pack(anchor="w", pady=(6, 13))
                ttk.Button(empty, text="Try demo feeds", command=self.toggle_demo).pack(anchor="w")
        self.arrange()

    def arrange(self, event=None):
        # A sidebar transition clips the board temporarily. Reflow the tiles once it settles.
        if self.sidebar_animation is not None:
            return
        if self.column_fit is not None:
            self.root.after_cancel(self.column_fit)
            self.column_fit = None
        width = self.wall.winfo_width()
        self.wall.itemconfigure(self.canvas_window, width=width)
        tiles = list(self.tiles.values())
        layout = self.layout.get()
        if not tiles:
            self.wall.itemconfigure(self.canvas_window, height=0)
            self.clear_fit_dividers()
            self.show_layout_controls(layout, 1)
            self.set_grid_columns(1)
            self.set_scroll_region()
            return
        self.no_live_notice.grid_remove()
        focused_tile = self.tiles.get(self.focused)
        if focused_tile is not None:
            tiles = [focused_tile]
        elif self.hide_offline.get():
            tiles = [tile for tile in tiles if tile.camera.id in self.receiving_video]
        else:
            tiles.sort(key=lambda tile: tile.camera.id not in self.receiving_video)
        if not tiles:
            self.hide_tiles_except(())
            self.wall.itemconfigure(self.canvas_window, height=0)
            self.clear_fit_dividers()
            self.show_layout_controls(layout, 1)
            self.set_grid_columns(1)
            self.no_live_notice.grid(row=0, column=0, sticky="ew", pady=24)
            self.set_scroll_region()
            return
        if not self.focused and layout in WINDOW_FIT_LAYOUTS:
            self.set_grid_columns(0)
            self.arrange_window_fit(layout, tiles, width)
            self.set_scroll_region()
            return
        self.clear_fit_dividers()
        self.hide_tiles_except(tiles)
        self.wall.itemconfigure(self.canvas_window, height=0)
        self.show_layout_controls("", 1)
        if self.focused:
            columns = 1
        elif layout == "Auto":
            columns = min(len(tiles), max(1, min(3, width // 460)))
        else:
            columns = min(int(layout[0]), len(tiles))
        self.set_grid_columns(columns)
        video_height = max(95, int((width / columns - 15) * GRID_SIZE[1] / GRID_SIZE[0]))
        preview_height = video_height
        if columns == 1:
            preview_height = min(video_height, max(1, self.wall.winfo_height() - 11))
        for index, tile in enumerate(tiles):
            if tile.frame.winfo_manager() != "grid":
                tile.frame.place_forget()
                tile.screen.pack_configure(fill="x", expand=False)
            tile.frame.grid(row=index // columns, column=index % columns, rowspan=1,
                            sticky="ew", padx=6, pady=(0, 11))
            tile.screen.configure(height=preview_height, width=1)
            tile.arrange_controls(width // columns)

        if columns == 1:
            self.column_fit = self.root.after_idle(self.fit_one_column, tiles, video_height)
        self.set_scroll_region()

    def set_grid_columns(self, count):
        if self.grid_columns != count:
            self.grid_columns = count
            for index in range(4):
                active = index < count
                self.content.grid_columnconfigure(index, weight=int(active), uniform="feeds" if active else "")

    def hide_tiles_except(self, tiles):
        # Keep the current video visible when resizing tiles in the same layout.
        for tile in set(self.tiles.values()).difference(tiles):
            tile.frame.grid_remove()
            tile.frame.place_forget()

    def show_layout_controls(self, layout, pages):
        state = (layout, pages > 1)
        if self.layout_bar_state != state:
            self.layout_bar_state = state
            for widget in self.layout_bar.winfo_children():
                widget.pack_forget()
            if layout == MAIN_GRID:
                self.main_picker_label.pack(side="left", padx=(0, 5))
                self.main_picker.pack(side="left")
            if layout in (MAIN_GRID, FIT_GRID):
                self.fit_reset.pack(side="right")
                self.fit_hint.pack(side="right", padx=8)
            if layout == CYCLE_GRID:
                self.cycle_picker_label.pack(side="left", padx=(0, 5))
                self.cycle_picker.pack(side="left")
            if pages > 1:
                self.page_next.pack(side="right")
                self.page_label.pack(side="right", padx=8)
                self.page_back.pack(side="right")
            if layout in WINDOW_FIT_LAYOUTS or pages > 1:
                self.layout_bar.pack(side="bottom", fill="x", before=self.wall, padx=14, pady=(0, 4))
            else:
                self.layout_bar.pack_forget()
        if pages > 1:
            self.page_label.configure(text=f"{self.layout_page + 1} / {pages}")
            self.page_back.configure(state="normal" if self.layout_page else "disabled")
            self.page_next.configure(state="normal" if self.layout_page + 1 < pages else "disabled")

    def arrange_window_fit(self, layout, tiles, width):
        if layout == CYCLE_GRID:
            self.cycle_index %= len(tiles)
            tiles = [tiles[self.cycle_index]]
            if self.cycle_deadline is None:
                self.cycle_deadline = monotonic() + self.cycle_seconds
        main = None
        if layout == MAIN_GRID:
            has_live = tiles[0].camera.id in self.receiving_video
            main = next((tile for tile in tiles if tile.camera.id == self.main_camera_id
                         and (not has_live or tile.camera.id in self.receiving_video)), tiles[0])
            tiles = [tile for tile in tiles if tile is not main]
        per_page = 3 if main else 4
        pages = max(1, (len(tiles) + per_page - 1) // per_page)
        self.layout_page = min(self.layout_page, pages - 1)
        self.show_layout_controls(layout, pages)
        page = tiles[self.layout_page * per_page:(self.layout_page + 1) * per_page]
        self.hide_tiles_except([main, *page] if main else page)
        if main:
            columns = [[main], page] if page else [[main]]
        elif len(page) <= 1:
            columns = [page]
        else:
            columns = [page[::2], page[1::2]]
        # Use actual occupied rows, not fixed three-row space. Geometry is
        # expressed relative to the viewport, so maximization and resizing preserve ratios.
        height = max(1, self.wall.winfo_height())
        self.wall.itemconfigure(self.canvas_window, width=width, height=height)
        prefix = "main" if main else "grid"
        profile = self.group_layout_profile()
        if main and len(columns) == 2 and not isinstance(profile.get("splits"), dict):
            profile["splits"] = {}
        if main and len(columns) == 2 and "main-x" not in profile["splits"]:
            profile["splits"]["main-x"] = [2 / 3]
        x_positions = self.fit_partition(width, len(columns), prefix + "-x", 230)
        used = set()
        gap = FIT_GAP
        for column, members in enumerate(columns):
            x0, x1 = x_positions[column:column + 2]
            left, right = x0 + (gap // 2 if column else 0), x1 - (gap // 2 if column + 1 < len(columns) else 0)
            row_key = f"{prefix}-{column}-{len(members)}"
            ys = self.fit_partition(height, len(members), row_key, 120)
            for row, tile in enumerate(members):
                top = ys[row] + (gap // 2 if row else 0)
                bottom = ys[row + 1] - (gap // 2 if row + 1 < len(members) else 0)
                tile_width = max(1, right - left)
                if tile.frame.winfo_manager() != "place":
                    tile.frame.grid_remove()
                    tile.screen.configure(width=1, height=1)
                    tile.screen.pack_configure(fill="both", expand=True)
                tile.arrange_controls(tile_width)
                tile.frame.place(x=left, y=top, width=tile_width, height=max(1, bottom - top))
            for index in range(1, len(ys) - 1):
                self.divider(row_key, "y", index, ys, left, ys[index] - gap // 2, right-left, gap, used)
        for index in range(1, len(x_positions) - 1):
            self.divider(prefix + "-x", "x", index, x_positions, x_positions[index] - gap // 2, 0, gap, height, used)
        self.clear_fit_dividers(used)
        self.wall.yview_moveto(0)

    def turn_page(self, step):
        self.layout_page = max(0, self.layout_page + step)
        self.arrange()

    def change_main_camera(self, event=None):
        index = self.main_picker.current()
        if index >= 0:
            self.main_camera_id = self.main_camera_choices[index]
            self.remember_group_layout()
            self.layout_page = 0
            self.persist()
            self.arrange()

    def change_cycle_seconds(self, event=None):
        try:
            seconds = int(self.cycle_value.get())
            if not 1 <= seconds <= 3600:
                raise ValueError
        except ValueError:
            self.cycle_value.set(str(self.cycle_seconds))
            return
        if seconds != self.cycle_seconds:
            self.cycle_seconds = seconds
            self.cycle_deadline = monotonic() + seconds
            self.persist()

    def fit_one_column(self, tiles, video_height):
        self.column_fit = None
        viewport_height = self.wall.winfo_height()
        for tile in tiles:
            # Overlay controls no longer consume vertical video space.
            available = max(1, viewport_height - 11)
            tile.screen.configure(height=min(video_height, available))
        if len(tiles) == 1:
            self.wall.yview_moveto(0)

    def set_scroll_region(self, event=None):
        content_height = self.content.winfo_height()
        viewport_height = self.wall.winfo_height()
        if not self.focused and self.layout.get() in WINDOW_FIT_LAYOUTS:
            content_height = viewport_height
        self.wall.configure(scrollregion=(0, 0, self.wall.winfo_width(),
                                          max(content_height, viewport_height)))
        if content_height <= viewport_height:
            self.wall.yview_moveto(0)

    def scroll(self, event):
        widget = str(event.widget)
        if event.widget == self.camera_list:
            return
        if event.widget == self.sidebar_overlay_view or widget.startswith(f"{self.sidebar_overlay_view}."):
            view = self.sidebar_overlay_view
        elif event.widget == self.sidebar_view or widget.startswith(f"{self.sidebar_view}."):
            view = self.sidebar_view
        elif event.widget == self.wall or widget.startswith(f"{self.wall}."):
            view = self.wall
        else:
            return
        if event.num not in (4, 5) and not event.delta:
            return
        first, last = view.yview()
        direction = -1 if event.num == 4 or (event.num != 5 and event.delta > 0) else 1
        if (direction < 0 and first <= 0.0) or (direction > 0 and last >= 1.0):
            return "break"
        view.yview_scroll(direction, "units")
        return "break"

    def show_all(self):
        self.group.set(ALL_GROUP)
        self.change_group()

    def change_group(self, event=None):
        self.focused = None
        self.restore_group_layout()
        self.persist()
        self.rebuild()
        self.wall.yview_moveto(0)

    def change_hide_offline(self):
        key = self.group.get().casefold()
        hidden = self.hide_offline_groups.copy()
        if self.hide_offline.get():
            hidden.add(key)
        else:
            hidden.discard(key)
        if self.persist(hide_offline_groups=hidden):
            self.hide_offline_groups = hidden
            self.arrange()
        else:
            self.hide_offline.set(key in self.hide_offline_groups)

    def change_layout(self, event=None):
        self.remember_group_layout()
        self.focused = None
        self.layout_page = self.cycle_index = 0
        self.cycle_deadline = None
        self.persist()
        self.reconcile_feeds(self.active_cameras())
        self.arrange()
        self.wall.yview_moveto(0)

    def toggle_focus(self, camera_id):
        self.focused = None if self.focused == camera_id else camera_id
        self.cycle_deadline = None
        self.reconcile_feeds(self.active_cameras())
        self.arrange()
        self.wall.yview_moveto(0)

    def exit_focus(self, event=None):
        if self.focused:
            self.toggle_focus(self.focused)

    def run_pan_tilt_task(self, tile, action, *, probe):
        self.pan_tilt_busy = True

        def worker():
            try:
                result = action()
            except (OSError, ValueError):
                self.pan_tilt_results.put((tile, probe, None, "Pan/tilt did not respond. Try again."))
            else:
                self.pan_tilt_results.put((tile, probe, result, ""))

        threading.Thread(target=worker, daemon=True).start()

    def refresh_pan_tilt(self):
        tile = self.tiles.get(self.focused)
        if tile is not self.pan_tilt_tile:
            previous = self.pan_tilt_tile
            self.pan_tilt_tile, self.pan_tilt = tile, None
            self.pan_tilt_checked = False
            if previous is not None and previous.frame.winfo_exists():
                previous.position_overlays()
        try:
            updated, probe, result, error = self.pan_tilt_results.get_nowait()
        except Empty:
            pass
        else:
            self.pan_tilt_busy = False
            if updated is tile and probe:
                self.pan_tilt_checked = True
                self.pan_tilt = result
                if result is not None:
                    tile.show_pan_tilt()
            elif updated is tile and self.pan_tilt is not None:
                tile.show_pan_tilt(error=error)
        if self.pan_tilt_busy or self.pan_tilt_checked or tile is None:
            return
        camera = tile.camera
        password = self.passwords.get(camera.id)
        if camera.kind == TAPO and camera.username and password:
            self.pan_tilt_checked = True
            self.run_pan_tilt_task(tile, lambda: OnvifPanTilt.discover(camera.address, camera.username, password),
                                   probe=True)

    def move_camera(self, tile, direction):
        controller = self.pan_tilt
        if (controller is None or self.pan_tilt_busy or tile is not self.pan_tilt_tile
                or tile.camera.id != self.focused):
            return
        tile.show_pan_tilt(busy=True)
        self.run_pan_tilt_task(tile, lambda: controller.nudge(direction), probe=False)

    def toggle_demo(self):
        self.demo = not self.demo
        self.egg_keys = ""
        if self.demo:
            self.group.set(ALL_GROUP)
        if not self.demo and self.focused and self.focused.startswith("demo-"):
            self.focused = None
        self.rebuild()

    def demo_egg_key(self, event):
        if (not self.demo or event.widget.winfo_toplevel() is not self.root
                or isinstance(event.widget, (tk.Entry, ttk.Entry, ttk.Combobox))):
            return
        self.egg_keys = (self.egg_keys + (event.char or " ").lower())[-3:]
        if self.egg_keys == "404":
            self.egg_keys = ""
            self.show_egg_tile("duck")
        elif self.egg_keys == "eee":
            self.egg_keys = ""
            tile = self.tiles.get(self.focused)
            if tile is not None and tile.camera.kind == DEMO:
                self.enhance_demo(tile.screen)

    def show_egg_tile(self, scene):
        if self.egg_tile is not None and self.egg_tile.winfo_exists():
            self.egg_tile.destroy()
        pane = self.egg_tile = tk.Frame(self.wall.master, bg=PANEL, padx=10, pady=5)
        pane.pack(before=self.wall, fill="x", padx=20, pady=(0, 8))
        title = "Printer Cam · 3:00 AM" if scene == "robot" else "Channel 404"
        heading = label(pane, title, bg=PANEL, bold=True)
        heading.pack(anchor="w")
        canvas = tk.Canvas(pane, height=88, bg=SCREEN, highlightthickness=0, cursor="hand2")
        canvas.pack(fill="x")
        for widget in (pane, heading, canvas):
            widget.bind("<Button-1>", lambda event: pane.destroy())
        if scene == "duck":
            canvas.create_oval(18, 37, 82, 72, fill="#f2ce53", outline="")
            canvas.create_oval(57, 18, 89, 52, fill="#f2ce53", outline="")
            canvas.create_polygon(84, 34, 101, 39, 84, 45, fill="#ef8e36")
            canvas.create_oval(75, 27, 80, 32, fill=SCREEN, outline="")
            canvas.create_text(114, 45, anchor="w", text="Suspect still at large", fill=TEXT, font=(FONT, 11))
            return
        canvas.create_rectangle(0, 71, 4000, 77, fill="#343b50", outline="")
        canvas.create_rectangle(16, 29, 48, 51, fill=ACCENT, outline="", tags="robot")
        canvas.create_rectangle(20, 53, 44, 68, fill="#8370ce", outline="", tags="robot")
        for x in (23, 36):
            canvas.create_rectangle(x, 36, x + 4, 40, fill=SCREEN, outline="", tags="robot")
        canvas.create_oval(43, 49, 66, 73, fill="#eab363", outline="", tags="robot")
        canvas.create_oval(50, 56, 59, 65, fill=SCREEN, outline="", tags="robot")
        timer = None
        offset = 0

        def walk():
            nonlocal timer, offset
            step = -offset - 70 if offset > canvas.winfo_width() else 3
            canvas.move("robot", step, 0)
            offset += step
            timer = canvas.after(40, walk)

        def stop(event):
            if timer is not None:
                canvas.after_cancel(timer)

        canvas.bind("<Destroy>", stop)
        timer = canvas.after(40, walk)

    @staticmethod
    def enhance_demo(canvas):
        tag = "enhanced-preview"
        center = canvas.winfo_width() / 2
        middle = canvas.winfo_height() / 2
        if canvas.find_withtag(tag):
            return
        colors = ("#6d5c8d", "#655684", "#6b5a8a", "#5f517c", "#695989", "#655580")
        for index, color in enumerate(colors):
            row, column = divmod(index, 3)
            x, y = center - 78 + column * 52, middle - 65 + row * 52
            canvas.create_rectangle(x, y, x + 52, y + 52, fill=color, outline="", tags=tag)
        canvas.create_text(center, middle + 55, text="Image enhanced", fill=TEXT, font=(FONT, 13, "bold"), tags=tag)
        def clear():
            canvas.delete(tag)
            canvas.unbind("<Destroy>", binding)

        timer = canvas.after(2400, clear)
        binding = canvas.bind("<Destroy>", lambda event: canvas.after_cancel(timer), add="+")

    def refresh_holiday_theme(self, *, force=False):
        theme = None
        if self.holiday_themes_enabled:
            today = date.today()
            if self.holiday_day == today and not force:
                return
            self.holiday_day = today
            theme = holiday_on(today, self.enabled_holidays)
        if theme != self.active_holiday:
            self.active_holiday = theme
            for tile in self.tiles.values():
                tile.update_holiday_trim()

    def tick(self):
        self.refresh_holiday_theme()
        playback_time = monotonic()
        try:
            viewer, result = self.mobile_results.get_nowait()
        except Empty:
            pass
        else:
            if viewer is self.mobile_viewer and result:
                self.mobile_status = result
        if self.mobile_viewer is not None:
            self.mobile_viewer.publish(self.cameras, self.custom_groups, self.feeds, Path(self.recording_folder))
        self.stopping_feeds = {feed for feed in self.stopping_feeds if feed.thread.is_alive()}
        live = 0
        receiving = set()
        executable = self.get_ffmpeg()
        snapshots = {camera_id: feed.snapshot() for camera_id, feed in self.feeds.items()}
        for camera_id, tile in self.tiles.items():
            feed = self.feeds.get(camera_id)
            if feed:
                snapshot = snapshots[camera_id]
                live += snapshot[0] == "Live"
                if snapshot[3] is not None:
                    receiving.add(camera_id)
            elif tile.camera.username and not self.passwords.get(camera_id):
                snapshot = ("Sign in", "Enter this camera’s password to connect.", 0, None)
            elif not executable:
                snapshot = ("Unavailable", "Open Setup to locate FFmpeg.", 0, None)
            else:
                snapshot = ("Connecting", "Waiting for the first frame.", 0, None)
            if not self.focused or camera_id == self.focused:
                preview = feed.desktop_snapshot(playback_time) if feed and self.buffer_desktop else snapshot
                tile.paint(*preview, frame_size=feed.frame_size if feed else GRID_SIZE,
                           recorder=feed.recorder if feed else None,
                           video_bitrate=feed.video_bitrate() if feed else None)
        self.update_camera_list(snapshots)
        self.refresh_pan_tilt()
        if receiving != self.receiving_video:
            self.receiving_video = receiving
            if not self.focused:
                self.arrange()
        if (self.layout.get() == CYCLE_GRID and not self.focused
                and self.cycle_deadline is not None and monotonic() >= self.cycle_deadline):
            if self.tiles and (not self.hide_offline.get() or self.receiving_video):
                self.cycle_index += 1
                self.cycle_deadline = monotonic() + self.cycle_seconds
                self.arrange()
        visible_count = sum(tile.camera.kind != DEMO for tile in self.tiles.values())
        status = f"{live} / {visible_count} live" if visible_count else ""
        if self.demo and self.group.get() == ALL_GROUP:
            status = (status + "  ·  " if status else "") + "Demo feeds"
        if self.summary.cget("text") != status:
            self.summary.configure(text=status)
        self.tick_id = self.root.after(round(1000 / self.desktop_fps), self.tick)

    def show_recordings(self, camera):
        if getattr(self.sidebar_panel, "recording_camera_id", None) == camera.id:
            return
        folder = Path(self.recording_folder)
        legacy_name = camera_slug(camera.name).casefold()
        if sum(camera_slug(item.name).casefold() == legacy_name for item in self.cameras) > 1:
            legacy_name = None

        panel = SidebarPanel(self, f"Recordings · {camera.name}")
        panel.recording_camera_id = camera.id
        status = tk.StringVar(value="Loading recordings…")
        label(panel, textvariable=status, color=MUTED, anchor="w").pack(fill="x", pady=(0, 8))
        buttons = tk.Frame(panel, bg=BG)
        buttons.pack(fill="x", pady=(0, 10))
        preview_slot = tk.Frame(panel, bg=SCREEN, height=RECORDING_PREVIEW_SIZE[1])
        preview_slot.pack(fill="x", pady=(0, 10))
        preview_slot.pack_propagate(False)
        preview = label(preview_slot, "Select a clip", color=MUTED, bg=SCREEN)
        preview.pack(fill="both", expand=True)

        body = tk.Frame(panel, bg=BG)
        body.pack(fill="x")
        listing = ttk.Treeview(body, columns=("recorded", "duration", "size"),
                               show="headings", selectmode="browse", height=6)
        for column, title, width in (
                ("recorded", "Recorded", 238), ("duration", "Duration", 78), ("size", "Size", 90)):
            listing.heading(column, text=title)
            listing.column(column, width=width, minwidth=60, stretch=column == "recorded",
                           anchor="w" if column == "recorded" else "e")
        scroll = ttk.Scrollbar(body, orient="vertical", command=listing.yview)
        listing.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        listing.pack(side="left", fill="x", expand=True)

        clips = {}
        previews = {}
        preview_bounds = RECORDING_PREVIEW_SIZE
        selected_path = None
        preview_busy = False

        def open_path(path):
            if os.name == "nt":
                os.startfile(path)
            else:
                command = "open" if sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([command, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def open_folder():
            try:
                open_path(camera_recording_folder(folder, camera.id, camera.name))
            except OSError as error:
                messagebox.showerror("Could not open camera folder", str(error), parent=panel)

        def play(event=None):
            selected = listing.selection()
            if not selected:
                return
            path, _ = clips[selected[0]]
            try:
                if not path.is_file():
                    raise OSError("The recording is no longer in the folder.")
                open_path(path)
            except OSError as error:
                messagebox.showerror("Could not open recording", str(error), parent=panel)

        def refresh():
            result = SimpleQueue()
            status.set("Loading recordings…")
            refresh_button.state(["disabled"])

            def scan():
                try:
                    recent = recent_recordings(folder, camera.id, legacy_name)
                except OSError:
                    result.put(([], "Could not read the recording folder. Check its location in Setup."))
                    return
                rows = []
                for timestamp, path in recent:
                    try:
                        duration, size = recording_details(path)
                    except OSError:
                        duration = size = None
                    rows.append((timestamp, path, duration, size))
                result.put((rows, ""))

            def show():
                try:
                    rows, error = result.get_nowait()
                except Empty:
                    panel.call_later(60, show)
                    return
                clips.clear()
                listing.delete(*listing.get_children())
                retained = {path for _, path, _, _ in rows}
                for path in previews.keys() - retained:
                    del previews[path]
                for timestamp, path, duration, size in rows:
                    item = listing.insert("", "end", values=(
                        timestamp.strftime("%b %d, %Y · %I:%M:%S %p"),
                        clip_duration_text(duration), clip_size_text(size),
                    ))
                    clips[item] = path, duration
                selected = next((item for item, (path, _) in clips.items() if path == selected_path),
                                next(iter(clips), None))
                if selected is not None:
                    listing.selection_set(selected)
                    listing.focus(selected)
                if error:
                    status.set(error)
                elif rows:
                    status.set(f"{len(rows)} recent " + ("clip" if len(rows) == 1 else "clips"))
                else:
                    status.set("No recordings found for this camera.")
                choose_clip()
                refresh_button.state(["!disabled"])

            threading.Thread(target=scan, daemon=True).start()
            panel.call_later(60, show)

        def render_preview(data):
            photo = None
            if data:
                try:
                    with Image.open(BytesIO(data)) as image:
                        fitted = ImageOps.contain(image, preview_bounds, Image.Resampling.LANCZOS)
                        photo = ImageTk.PhotoImage(fitted, master=preview)
                except (OSError, ValueError):
                    pass
            preview.configure(image=photo or "", text="" if photo else "Preview unavailable")
            preview.image = photo

        def resize_preview(event):
            nonlocal preview_bounds
            max_width, max_height = RECORDING_PREVIEW_SIZE
            width = min(event.width, max_width)
            if width < 2 or width == preview_bounds[0]:
                return
            preview_bounds = (width, max(1, round(width * max_height / max_width)))
            preview_slot.configure(height=preview_bounds[1])
            if data := previews.get(selected_path):
                render_preview(data)

        def load_preview():
            nonlocal preview_busy
            selection = listing.selection()
            if not selection or preview_busy:
                return
            path, duration = clips[selection[0]]
            if path in previews:
                render_preview(previews[path])
                return
            ffmpeg = self.get_ffmpeg()
            result = SimpleQueue()
            preview_busy = True
            threading.Thread(target=lambda: result.put(recording_preview(path, ffmpeg, duration)),
                             daemon=True).start()

            def poll():
                nonlocal preview_busy
                try:
                    data = result.get_nowait()
                except Empty:
                    panel.call_later(60, poll)
                    return
                preview_busy = False
                previews[path] = data
                if path == selected_path:
                    render_preview(data)
                else:
                    load_preview()

            panel.call_later(60, poll)

        def choose_clip(event=None):
            nonlocal selected_path
            selection = listing.selection()
            play_button.state(["!disabled"] if selection else ["disabled"])
            path = clips[selection[0]][0] if selection else None
            if path != selected_path:
                selected_path = path
                preview.image = None
                preview.configure(image="", text="Loading preview…" if path else "Select a clip")
                load_preview()

        refresh_button = ttk.Button(buttons, text="Refresh", command=refresh)
        refresh_button.pack(side="left")
        ttk.Button(buttons, text="Open folder", command=open_folder).pack(side="left", padx=(8, 0))
        play_button = ttk.Button(buttons, text="Play clip", style="Accent.TButton", command=play)
        play_button.pack(side="right")
        choose_clip()
        preview_slot.bind("<Configure>", resize_preview)
        listing.bind("<<TreeviewSelect>>", choose_clip)
        listing.bind("<Double-Button-1>", play)
        listing.bind("<Return>", play)
        refresh()

    def setup(self):
        dialog = panel = SidebarPanel(self, "Setup")
        sidebar_mode = tk.StringVar(value=self.sidebar_mode)
        label(panel, "Sidebar expansion", size=12, bold=True).pack(anchor="w")
        ttk.Combobox(panel, textvariable=sidebar_mode, values=SIDEBAR_MODES,
                     state="readonly", width=14).pack(anchor="w", pady=(4, 0))
        label(panel, "Overlay keeps the camera grid the same size while the sidebar expands.",
              color=MUTED, wraplength=415, justify="left").pack(anchor="w", pady=(4, 0))
        holidays = tk.Frame(panel, bg=BG)
        holidays.pack(fill="x", pady=(14, 0))
        label(holidays, "Holiday themes", size=12, bold=True).pack(anchor="w", pady=(0, 5))
        holiday_enabled = tk.BooleanVar(value=self.holiday_themes_enabled)
        ttk.Checkbutton(holidays, text="Enable holiday themes", variable=holiday_enabled).pack(anchor="w")
        choices = tk.Frame(holidays, bg=BG)
        choices.pack(fill="x", pady=(4, 0))
        titles = {title: theme for theme, (title, _) in HOLIDAY_THEMES.items()}
        holiday_choices = {}
        for index, (title, theme) in enumerate(titles.items()):
            selected = tk.BooleanVar(value=theme in self.enabled_holidays)
            holiday_choices[theme] = selected
            row, column = divmod(index, 2)
            ttk.Checkbutton(choices, text=title, variable=selected).grid(row=row, column=column, sticky="w",
                                                                        padx=(0, 14))

        preview_controls = tk.Frame(holidays, bg=BG)
        preview_controls.pack(fill="x", pady=(6, 0))
        preview_theme = ttk.Combobox(preview_controls, values=tuple(titles), state="readonly", width=18)
        preview_theme.current(0)
        preview_theme.pack(side="left")
        theme_preview = tk.Canvas(holidays, height=98, bg=SCREEN, highlightthickness=0)
        preview_caption = theme_preview.create_text(0, 0, text="Theme preview", fill=MUTED, font=(FONT, 10))

        def render_theme_preview(event=None):
            width, height = theme_preview.winfo_width(), theme_preview.winfo_height()
            theme_preview.coords(preview_caption, width / 2, height / 2)
            draw_holiday_trim(theme_preview, titles[preview_theme.get()])

        def show_theme_preview():
            theme_preview.pack(fill="x", pady=(6, 0))
            render_theme_preview()

        theme_preview.bind("<Configure>", render_theme_preview)
        preview_theme.bind("<<ComboboxSelected>>", render_theme_preview)
        ttk.Button(preview_controls, text="Preview", command=show_theme_preview).pack(side="left", padx=(8, 0))

        label(panel, "FFmpeg", size=12, bold=True).pack(anchor="w", pady=(12, 0))
        label(panel, "Camera Wall uses FFmpeg to open the video feeds.",
              color=MUTED).pack(anchor="w", pady=(5, 6))
        current = self.get_ffmpeg()
        label(panel, f"Detected: {current}" if current else "FFmpeg could not be found.",
              color=GOOD if current else WARN, wraplength=415, justify="left").pack(anchor="w")
        label(panel, "Leave the path blank to use automatic detection. On Windows, run the launcher to set up FFmpeg.",
              color=MUTED, wraplength=415, justify="left").pack(anchor="w", pady=(8, 8))
        row = tk.Frame(panel, bg=BG)
        row.pack(fill="x")
        path = tk.StringVar(value=self.ffmpeg_path)
        ttk.Entry(row, textvariable=path, width=12).pack(side="left", fill="x", expand=True)

        def browse():
            found = filedialog.askopenfilename(parent=dialog, title="Select FFmpeg executable")
            if found:
                path.set(found)

        def apply():
            selected = path.get().strip()
            if selected and not Path(selected).is_file():
                messagebox.showerror("FFmpeg path", "Select the FFmpeg executable.", parent=dialog)
                return
            folder = Path(recordings.get().strip() or DEFAULT_RECORDING_FOLDER).expanduser()
            if not folder.is_absolute() or (folder.exists() and not folder.is_dir()):
                messagebox.showerror("Recording folder", "Select a valid folder.", parent=dialog)
                return
            days_text = retention.get().strip()
            if days_text and (not days_text.isascii() or not days_text.isdecimal() or len(days_text) > 5):
                messagebox.showerror("Recording retention", "Enter a whole number of days, or leave it blank.",
                                     parent=dialog)
                return
            days = int(days_text or 0)
            login = mobile_login.get().strip()
            if mobile_enabled.get() and not login:
                messagebox.showerror("Mobile access", "Enter your Tailscale account login.", parent=dialog)
                return
            if days_text and not 1 <= days <= MAX_RETENTION_DAYS:
                messagebox.showerror("Recording retention", f"Enter 1 to {MAX_RETENTION_DAYS:,} days, or leave it blank.",
                                     parent=dialog)
                return
            if days and (days != self.retention_days or str(folder) != self.recording_folder):
                cutoff = datetime.now() - timedelta(days=days)
                try:
                    count = sum(1 for _ in expired_recordings(folder, cutoff))
                except OSError:
                    messagebox.showerror("Recording retention", "Camera Wall could not scan that folder.",
                                         parent=dialog)
                    return
                if not messagebox.askyesno(
                    "Enable recording cleanup",
                    f"{count:,} finished clips currently exceed this limit. Camera Wall will permanently "
                    f"delete clips older than {days:,} days in this folder each time it opens. Continue?",
                    parent=dialog,
                ):
                    return
            if not self.persist(ffmpeg=selected, recording_folder=str(folder), retention_days=days):
                return
            try:
                rates = tuple(int(v.get()) for v in (desktop_rate, recording_rate, mobile_rate))
                if any(rate not in DESKTOP_FRAME_RATES for rate in rates):
                    raise ValueError()
            except ValueError:
                messagebox.showerror("Frame rates", "Select a listed frame rate.", parent=dialog)
                return
            mobile_settings = (mobile_enabled.get(), login, mobile_autostart.get())
            mobile_changed = mobile_settings != (self.mobile_enabled, self.mobile_login, self.mobile_autostart)
            restart_feeds = mobile_changed or (
                selected, str(folder), rates, prefer_nvenc.get()
            ) != (
                self.ffmpeg_path, self.recording_folder,
                (self.desktop_fps, self.recording_fps, self.mobile_fps), self.prefer_nvenc,
            )
            selected_holidays = [theme for theme, choice in holiday_choices.items() if choice.get()]
            try:
                atomic_text(PERFORMANCE_PATH, json.dumps({
                    **dict(zip(("desktop_fps", "recording_fps", "mobile_fps"), rates)),
                    "buffer_desktop": buffer_desktop.get(),
                    "sidebar_mode": sidebar_mode.get(),
                    "holiday_themes": {"enabled": holiday_enabled.get(), "selected": selected_holidays},
                    "prefer_nvenc": prefer_nvenc.get()}))
            except OSError:
                messagebox.showerror("Setup", "Could not save performance settings.", parent=dialog)
                return
            self.desktop_fps, self.recording_fps, self.mobile_fps = rates
            self.buffer_desktop = buffer_desktop.get()
            self.prefer_nvenc = prefer_nvenc.get()
            if self.mobile_viewer is not None:
                self.mobile_viewer.max_fps = self.mobile_fps
                self.mobile_viewer.prefer_nvenc = self.prefer_nvenc
            if mobile_changed:
                try:
                    atomic_text(MOBILE_PATH, json.dumps({"enabled": mobile_enabled.get(), "login": login,
                                                         "autostart": mobile_autostart.get()}))
                except OSError:
                    messagebox.showerror("Mobile access", "Could not save mobile settings.", parent=dialog)
                    return
                self.mobile_enabled, self.mobile_login, self.mobile_autostart = mobile_settings
                self.configure_mobile()
            self.ffmpeg_path = selected
            self.recording_folder = str(folder)
            self.retention_days = days
            if restart_feeds:
                for camera_id in list(self.feeds):
                    self.stop_feed(camera_id)
                self.rebuild()
            else:
                self.reconcile_feeds(self.active_cameras())
            if self.sidebar_mode != sidebar_mode.get():
                self.cancel_sidebar_animation()
                self.sidebar_mode = sidebar_mode.get()
                self.set_sidebar_width(self.sidebar_target_width)
                self.arrange()
            self.holiday_themes_enabled = holiday_enabled.get()
            self.enabled_holidays = set(selected_holidays)
            self.refresh_holiday_theme(force=True)
            dialog.destroy()

        ttk.Button(row, text="Browse…", command=browse).pack(side="left", padx=(8, 0))

        label(panel, "Video frame rates", size=12, bold=True).pack(anchor="w", pady=(12, 5))
        rate_row = tk.Frame(panel, bg=BG)
        rate_row.pack(fill="x")
        desktop_rate = tk.StringVar(value=str(self.desktop_fps))
        recording_rate = tk.StringVar(value=str(self.recording_fps))
        mobile_rate = tk.StringVar(value=str(self.mobile_fps))
        for title, variable in (("Desktop FPS", desktop_rate), ("Recording FPS", recording_rate),
                                ("Mobile maximum FPS", mobile_rate)):
            cell = tk.Frame(rate_row, bg=BG)
            cell.pack(side="left", padx=(0, 12))
            label(cell, title).pack(anchor="w")
            ttk.Combobox(cell, textvariable=variable, values=DESKTOP_FRAME_RATES,
                         state="readonly", width=9).pack(anchor="w")
        label(panel, "The decoder uses the highest required rate. Higher mobile limits increase PC load even without viewers.",
              color=MUTED, wraplength=415, justify="left").pack(anchor="w", pady=(4, 0))
        buffer_desktop = tk.BooleanVar(value=self.buffer_desktop)
        ttk.Checkbutton(panel, text="Buffer desktop previews by 500 ms", variable=buffer_desktop).pack(
            anchor="w", pady=(6, 0))

        prefer_nvenc = tk.BooleanVar(value=self.prefer_nvenc)
        gpu_row = tk.Frame(panel, bg=BG)
        gpu_row.pack(fill="x", pady=(5, 0))
        ttk.Checkbutton(gpu_row, text="Prefer NVIDIA NVENC for H.264 and clips", variable=prefer_nvenc).pack(side="left")
        gpu_status = tk.StringVar(value="Software fallback is automatic.")
        label(panel, "", textvariable=gpu_status, color=MUTED, wraplength=415, justify="left").pack(anchor="w")

        def test_nvenc():
            executable = path.get().strip() or self.get_ffmpeg()
            if not executable:
                gpu_status.set("FFmpeg not available.")
                return
            gpu_status.set("Testing a real H.264 hardware encode…")
            gpu_test.configure(state="disabled")
            result = SimpleQueue()
            threading.Thread(target=lambda: result.put(nvenc_available(executable, refresh=True)), daemon=True).start()
            def check():
                try:
                    supported = result.get_nowait()
                except Empty:
                    dialog.call_later(250, check)
                    return
                gpu_test.configure(state="normal")
                gpu_status.set("NVIDIA hardware encode succeeded." if supported else "NVENC unavailable; software encoding will be used.")
            dialog.call_later(250, check)
        gpu_test = ttk.Button(gpu_row, text="Test NVIDIA", command=test_nvenc)
        gpu_test.pack(side="right")
        label(panel, "Motion clips folder", size=12, bold=True).pack(anchor="w", pady=(14, 5))
        clip_row = tk.Frame(panel, bg=BG)
        clip_row.pack(fill="x")
        recordings = tk.StringVar(value=self.recording_folder)
        ttk.Entry(clip_row, textvariable=recordings, width=12).pack(side="left", fill="x", expand=True)

        def browse_recordings():
            found = filedialog.askdirectory(parent=dialog, title="Select motion clips folder")
            if found:
                recordings.set(found)

        ttk.Button(clip_row, text="Browse…", command=browse_recordings).pack(side="left", padx=(8, 0))
        retention_row = tk.Frame(panel, bg=BG)
        retention_row.pack(fill="x", pady=(12, 0))
        label(retention_row, "Keep recordings for").pack(side="left", padx=(0, 8))
        retention = tk.StringVar(value=str(self.retention_days) if self.retention_days else "")
        ttk.Entry(retention_row, textvariable=retention, width=7).pack(side="left")
        label(retention_row, "days · leave blank to keep forever", color=MUTED).pack(side="left", padx=8)
        label(panel, "Mobile access", size=12, bold=True).pack(anchor="w", pady=(14, 5))
        mobile_enabled = tk.BooleanVar(value=self.mobile_enabled)
        mobile_login = tk.StringVar(value=self.mobile_login)
        mobile_autostart = tk.BooleanVar(value=self.mobile_autostart)
        ttk.Checkbutton(panel, text="Enable private mobile viewer", variable=mobile_enabled).pack(anchor="w")
        ttk.Checkbutton(panel, text="Start Tailscale and Serve when Camera Wall opens",
                        variable=mobile_autostart).pack(anchor="w", pady=(4, 0))
        label(panel, "Authorized Tailscale login").pack(anchor="w", pady=(5, 2))
        ttk.Entry(panel, textvariable=mobile_login, width=44).pack(fill="x")
        label(panel, "Keep Camera Wall open. Mobile access connects all saved cameras.",
              color=MUTED, wraplength=415, justify="left").pack(anchor="w", pady=(5, 0))
        if self.mobile_status:
            label(panel, self.mobile_status, color=MUTED, wraplength=415, justify="left").pack(anchor="w")
        command = f"tailscale serve --bg --https=8443 http://127.0.0.1:{MOBILE_PORT}"
        ttk.Button(panel, text="Copy Tailscale setup command",
                   command=lambda: (dialog.clipboard_clear(), dialog.clipboard_append(command))).pack(anchor="w", pady=4)
        def install_rtc():
            if not messagebox.askyesno("WebRTC support", "Install optional WebRTC dependencies into Camera Wall's Python runtime? Internet access is required.", parent=dialog):
                return
            rtc_button.configure(state="disabled", text="Installing WebRTC…")
            result = SimpleQueue()
            def worker():
                try:
                    subprocess.run([sys.executable, "-m", "pip", "install", "--only-binary=:all:",
                                    "--disable-pip-version-check", "--no-input", "aiortc>=1.10,<2"],
                                   check=True, timeout=180, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    result.put(True)
                except (OSError, subprocess.SubprocessError):
                    result.put(False)
            def check():
                try:
                    success = result.get_nowait()
                except Empty:
                    dialog.call_later(500, check)
                    return
                rtc_button.configure(state="normal", text="Install optional WebRTC support")
                messagebox.showinfo("WebRTC support", "Installed. Restart Camera Wall, then choose WebRTC on your phone." if success else "Installation failed. JPEG, MJPEG and H.264 remain available.", parent=dialog)
            threading.Thread(target=worker, daemon=True).start()
            dialog.call_later(500, check)
        rtc_button = ttk.Button(panel, text="Install optional WebRTC support", command=install_rtc)
        rtc_button.pack(anchor="w", pady=4)
        ttk.Button(panel, text="Apply", style="Accent.TButton", command=apply).pack(
            anchor="e", pady=(10, 0)
        )

    def run_update_task(self, action, complete):
        self.update_busy = True
        result = SimpleQueue()

        def worker():
            try:
                result.put((action(), None))
            except (OSError, ValueError) as error:
                result.put((None, str(error)))

        def poll():
            self.startup_update_timer = None
            # Let a user finish the active sidebar panel before restarting.
            if self.sidebar_panel is not None:
                self.startup_update_timer = self.root.after(150, poll)
                return
            try:
                value, error = result.get_nowait()
            except Empty:
                self.startup_update_timer = self.root.after(150, poll)
                return
            self.update_busy = False
            complete(value, error)

        threading.Thread(target=worker, daemon=True).start()
        self.startup_update_timer = self.root.after(150, poll)

    def check_startup_update(self):
        self.startup_update_timer = None
        try:
            if startup_updates_enabled():
                self.check_github_update(manual=False)
        except OSError:
            pass

    def check_github_update(self, *, manual):
        if self.update_busy:
            if manual:
                messagebox.showinfo("Camera Wall updates", "An update check or download is in progress.",
                                    parent=self.root)
            return

        def checked(release, error):
            if error:
                if manual:
                    messagebox.showerror("Camera Wall updates", error, parent=self.root)
                return
            if release is None:
                if manual:
                    messagebox.showinfo("Camera Wall updates", "Camera Wall is up to date.", parent=self.root)
                return
            if not messagebox.askyesno(
                "Camera Wall updates", f"Download and install Camera Wall {release.version}? "
                "The app will restart after the download is verified.", parent=self.root
            ):
                return

            def downloaded(contents, download_error):
                if download_error:
                    messagebox.showerror("Camera Wall updates", download_error, parent=self.root)
                    return
                try:
                    staging = stage_package(contents, release)
                except (OSError, ValueError, SyntaxError, zipfile.BadZipFile, KeyError, TypeError) as error:
                    messagebox.showerror("Camera Wall updates", str(error), parent=self.root)
                    return
                self.pending_update = staging, release
                self.close()

            self.run_update_task(lambda: download_github_update(release), downloaded)

        self.run_update_task(latest_github_update, checked)

    def updates(self):
        dialog = panel = SidebarPanel(self, "Updates")
        version_label = label(panel, f"Camera Wall {CURRENT_VERSION}", size=15, bold=True)
        version_label.pack(anchor="w")
        pattern = None

        def toggle_pattern():
            nonlocal pattern
            if pattern is not None and pattern.winfo_exists():
                pattern.destroy()
            else:
                pattern = show_test_pattern(panel, version_label)

        after_clicks(version_label, 5, toggle_pattern)
        for change in CURRENT_CHANGES:
            label(panel, f"• {change}", color=MUTED, wraplength=430,
                  justify="left").pack(anchor="w", pady=(2, 0))
        try:
            enabled = startup_updates_enabled()
        except OSError:
            enabled = True
        startup = tk.BooleanVar(value=enabled)

        def set_startup():
            try:
                atomic_text(STARTUP_FILE, "on" if startup.get() else "off")
            except OSError as error:
                startup.set(not startup.get())
                messagebox.showerror("Camera Wall updates", str(error), parent=dialog)

        def check():
            dialog.destroy()
            self.check_github_update(manual=True)

        ttk.Checkbutton(panel, text="Check GitHub for updates on launch", variable=startup,
                        command=set_startup).pack(anchor="w", pady=(12, 8))
        buttons = tk.Frame(panel, bg=BG)
        buttons.pack(anchor="e")
        ttk.Button(buttons, text="GitHub Releases",
                   command=lambda: webbrowser.open_new_tab(GITHUB_PAGE + "/releases")).pack(side="left", padx=(0, 8))
        ttk.Button(buttons, text="Check for updates", style="Accent.TButton",
                   command=check).pack(side="left")

    def report_bug(self):
        dialog = panel = SidebarPanel(self, "Report a bug")
        label(panel, "Your title, description and diagnostics below will be posted publicly on GitHub.",
              color=MUTED, wraplength=415, justify="left").pack(anchor="w", pady=(4, 10))
        label(panel, "Title").pack(anchor="w")
        title = ttk.Entry(panel, width=28)
        title.pack(fill="x", pady=(0, 8))
        label(panel, "What happened? Include steps to reproduce and omit private details.",
              wraplength=415, justify="left").pack(anchor="w")
        details = tk.Text(panel, height=7, width=30, wrap="word", bg=SCREEN, fg=TEXT,
                          insertbackground=TEXT, font=(FONT, 10))
        details.pack(fill="both", expand=True, pady=(0, 8))
        diagnostics = f"Camera Wall {CURRENT_VERSION} · {sys.platform} {os_version()} · Layout: {self.layout.get()}"
        label(panel, diagnostics, color=MUTED, wraplength=415, justify="left").pack(anchor="w")
        store = CredentialStore.open()
        credential_name = "GitHub/issue-token"
        try:
            saved = store.read(credential_name) if store else None
            prior_token = json.loads(saved[1])[0] if saved else ""
        except (OSError, ValueError, IndexError, TypeError):
            prior_token = ""
        label(panel, "GitHub token with Issues write access", color=MUTED).pack(anchor="w", pady=(10, 0))
        token = ttk.Entry(panel, show="•")
        token.insert(0, prior_token)
        token.pack(fill="x")
        remember = tk.BooleanVar(value=bool(prior_token))
        if store:
            ttk.Checkbutton(panel, text="Remember token on this PC", variable=remember).pack(anchor="w")
        status = tk.StringVar()
        label(panel, textvariable=status, color=MUTED, wraplength=415, justify="left").pack(anchor="w", pady=6)
        buttons = tk.Frame(panel, bg=BG)
        buttons.pack(anchor="e")
        def open_draft():
            subject = title.get().strip()
            description = details.get("1.0", "end-1c").strip()
            fields = {"title": subject[:256], "body": f"{description[:10000]}\n\n---\n{diagnostics}"}
            url = f"{GITHUB_PAGE}/issues/new?{urlencode(fields)}"
            if len(url) > 6000:
                status.set("The draft is too long to open as a link. Shorten it or submit in the app.")
                return
            webbrowser.open_new_tab(url)

        ttk.Button(buttons, text="Review on GitHub", command=open_draft).pack(side="left", padx=(0, 8))
        result = SimpleQueue()

        def submit():
            subject = title.get().strip()
            description = details.get("1.0", "end-1c").strip()
            secret = token.get().strip()
            if not subject or not description or not secret:
                status.set("Enter a title, description and GitHub token.")
                return
            if len(subject) > 256 or len(description) > 10000:
                status.set("Use up to 256 characters for the title and 10,000 for the description.")
                return
            if not messagebox.askyesno("Submit public issue", "Post this report publicly to Camera Wall Issues?",
                                       parent=dialog):
                return
            if store:
                try:
                    record = ("GitHub", json.dumps([secret])) if remember.get() else None
                    store.write(credential_name, record)
                except OSError:
                    status.set("Windows could not save the token. Clear Remember token to send it once.")
                    if remember.get():
                        return
            send.configure(state="disabled")
            status.set("Submitting to GitHub…")

            def worker():
                try:
                    number = submit_bug_report(subject, f"{description}\n\n---\n{diagnostics}", secret)
                except HTTPError as error:
                    result.put((None, f"GitHub returned HTTP {error.code}. Check the token's Issues permission."))
                except (OSError, ValueError):
                    result.put((None, "GitHub did not confirm the submission. Check Issues before retrying."))
                else:
                    result.put((number, None))

            def poll():
                try:
                    number, error = result.get_nowait()
                except Empty:
                    dialog.call_later(150, poll)
                    return
                if error:
                    status.set(error)
                    send.configure(state="normal")
                else:
                    status.set(f"Submitted GitHub issue #{number}.")
                    open_issue.configure(command=lambda: webbrowser.open_new_tab(f"{GITHUB_PAGE}/issues/{number}"))
                    open_issue.pack(side="left")

            threading.Thread(target=worker, daemon=True).start()
            dialog.call_later(150, poll)

        send = ttk.Button(buttons, text="Submit public issue", style="Accent.TButton", command=submit)
        send.pack(side="left")
        open_issue = ttk.Button(buttons, text="View issue")
        title.focus_set()

    def track_window_size(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        if event is not None:
            self.resize_sidebar(event.width)
            if self.sidebar_panel is not None:
                self.place_sidebar_overlay(event.width)
        state = self.root.state()
        if state == "zoomed":
            self.window_maximized = True
        elif state == "normal" and self.root.winfo_ismapped():
            size = (self.root.winfo_width(), self.root.winfo_height())
            if size[0] >= MIN_WINDOW_SIZE[0] and size[1] >= MIN_WINDOW_SIZE[1]:
                self.window_size = size
                self.window_maximized = False

    def close(self):
        self.cancel_sidebar_animation()
        if self.startup_update_timer is not None:
            self.root.after_cancel(self.startup_update_timer)
            self.startup_update_timer = None
        if self.mobile_viewer is not None:
            self.mobile_viewer.close()
            self.mobile_viewer = None
        self.track_window_size()
        try:
            atomic_text(WINDOW_PATH, json.dumps({
                "size": self.window_size, "maximized": self.window_maximized,
                "sidebar_collapsed": self.sidebar_collapsed,
            }))
        except OSError:
            pass
        if self.column_fit is not None:
            self.root.after_cancel(self.column_fit)
        if self.tick_id is not None:
            self.root.after_cancel(self.tick_id)
        for camera_id in list(self.feeds):
            self.stop_feed(camera_id)
        deadline = monotonic() + 6
        for feed in self.stopping_feeds:
            feed.thread.join(max(0, deadline - monotonic()))
        self.sidebar_panel = None
        self.root.destroy()


def finish_update(staging, release):
    try:
        activate(staging, release)
        launcher = ROOT / "CameraWall.exe"
        command = [str(launcher)] if os.name == "nt" and launcher.is_file() else [
            sys.executable, str(ROOT / "boot_camera_wall.py")
        ]
        subprocess.Popen([*command, "--skip-startup-update"], cwd=ROOT)
    except (OSError, ValueError) as error:
        show_install_error(error)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def show_install_error(error):
    dialog = tk.Tk()
    dialog.withdraw()
    messagebox.showerror("Camera Wall update", f"Could not finish the update.\n\n{error}", parent=dialog)
    dialog.destroy()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="View Tapo and Creality cameras in one desktop window.")
    parser.add_argument("--demo", action="store_true", help="Start with two generated test feeds.")
    parser.add_argument("--skip-startup-update", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name == "nt":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(WINDOWS_APP_ID)
    root = tk.Tk()
    set_window_icon(root)
    if os.name == "nt":
        def on_window_mapped(event):
            if event.widget is root:
                set_taskbar_pin_target(root)

        root.bind("<Map>", on_window_mapped, add="+")
    wall = Wall(root, args.demo)
    wall.clean_expired_clips()
    if not args.demo and not args.skip_startup_update:
        wall.startup_update_timer = root.after(350, wall.check_startup_update)
    root.mainloop()
    if wall.pending_update:
        finish_update(*wall.pending_update)
