"""Start the active Camera Wall release from the permanent installation folder."""

import json
import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".camera-wall-update"
VERSION_PATTERN = r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}"


def app_directory():
    try:
        version = (STATE / "current").read_text(encoding="ascii").strip()
        original = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
        if re.fullmatch(VERSION_PATTERN, version) and re.fullmatch(VERSION_PATTERN, original):
            if tuple(map(int, version.split("."))) > tuple(map(int, original.split("."))):
                app = STATE / "versions" / version
                if (app / "camera_wall.py").is_file():
                    return app
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return ROOT


if __name__ == "__main__":
    app = app_directory()
    sys.path.insert(0, str(app))
    if sys.argv[1:] == ["--test-k1-camera"]:
        runpy.run_path(str(app / "test_k1_camera.py"), run_name="__main__")
    else:
        runpy.run_path(str(app / "camera_wall.py"), run_name="__main__")
