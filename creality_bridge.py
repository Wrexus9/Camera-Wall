"""Convert Creality's LAN WebRTC camera to a loopback-only RTSP stream."""

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
from contextlib import contextmanager
from time import monotonic

from boot_camera_wall import ROOT


def find_bridge():
    name = "go2rtc.exe" if os.name == "nt" else "go2rtc"
    portable = ROOT / name
    return str(portable) if portable.is_file() else shutil.which(name)


@contextmanager
def open_bridge(executable, endpoint, stop_event):
    # go2rtc needs the actual RTSP port for its SDP. Pick a free loopback port,
    # then confirm the child acquired it before letting the decoder connect.
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    address = f"127.0.0.1:{port}"
    config = {
        "app": {"modules": ["streams", "rtsp", "webrtc"]},
        "api": {"listen": ""},
        "rtsp": {"listen": address},
        "webrtc": {"listen": "", "ice_servers": []},
        "streams": {"printer": f"webrtc:{endpoint}#format=creality"},
        "log": {"format": "json", "output": "stdout", "rtsp": "info"},
    }
    process = subprocess.Popen(
        [executable, "-config", json.dumps(config)], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    readiness = queue.SimpleQueue()
    last_error = (0.0, "")

    def error_since(started):
        timestamp, detail = last_error
        return detail if timestamp >= started else ""

    def read_log():
        nonlocal last_error
        for line in process.stdout:
            try:
                entry = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(entry, dict):
                continue
            if entry.get("message") == "[rtsp] listen":
                readiness.put(entry.get("addr") == address and entry.get("level") == "info")
            error = entry.get("error")
            if entry.get("level") in {"warn", "error"} and isinstance(error, str):
                # Keep the useful failure text without URLs or multiline log content.
                detail = re.sub(r"(?:https?|rtsp)://[^\s\"<>]+", "[stream URL]", error)
                last_error = monotonic(), " ".join(detail.split())[:240]
        readiness.put(False)

    reader = threading.Thread(target=read_log, daemon=True)
    reader.start()
    try:
        for _ in range(50):
            if stop_event.is_set():
                yield None, error_since
                return
            try:
                ready = readiness.get(timeout=0.1)
            except queue.Empty:
                continue
            if ready:
                yield f"rtsp://{address}/printer", error_since
                return
            break
        raise OSError("go2rtc could not start its local RTSP listener.")
    finally:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait()
        reader.join()
        process.stdout.close()
