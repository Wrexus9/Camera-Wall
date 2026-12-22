"""Prepare the app files and build the OTA archive using release metadata."""
import json
from pathlib import Path
from shutil import copy2
import zipfile

ROOT = Path(__file__).resolve().parents[1]
APP_FILES = (
    "boot_camera_wall.py", "camera_wall.py", "creality_bridge.py", "credentials.py",
    "motion.py", "streams.py", "test_k1_camera.py", "updates.py", "version.json",
    "README.md", "Launch-Camera-Wall.cmd", "Test-K1-Max-Camera.cmd",
    "requirements.txt", "requirements-windows.txt",
)


def package():
    version = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
    stage = ROOT / "release-stage" / "app"
    stage.mkdir(parents=True, exist_ok=True)
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    with zipfile.ZipFile(dist / f"Camera_Wall-{version}.zip", "w", zipfile.ZIP_DEFLATED) as output:
        for name in APP_FILES:
            source = ROOT / name
            copy2(source, stage / name)
            output.write(source, f"CameraWall/{name}")
    print(version)


if __name__ == "__main__":
    package()
