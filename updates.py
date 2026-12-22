"""Check and stage Camera Wall releases from a configured HTTPS feed or shared folder."""

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

from boot_camera_wall import STATE, VERSION_PATTERN

MAX_PACKAGE = 64 * 1024 * 1024
FILES = {
    "camera_wall.py", "streams.py", "motion.py", "credentials.py", "creality_bridge.py",
    "test_k1_camera.py", "updates.py", "version.json", "README.md",
}
REQUIRED_FILES = FILES - {"README.md"}
STARTUP_FILE = STATE / "startup-check"
GITHUB_REPO = "Wrexus9/Camera-Wall"
GITHUB_PAGE = f"https://github.com/{GITHUB_REPO}"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}"
MAX_RELEASE_RESPONSE = 2 * 1024 * 1024
VERSION_METADATA = json.loads(Path(__file__).with_name("version.json").read_text(encoding="utf-8"))
CURRENT_VERSION = VERSION_METADATA["version"]
CURRENT_CHANGES = VERSION_METADATA.get("changes", ())


@dataclass(frozen=True)
class Release:
    version: str
    package: str
    sha256: str


def version_tuple(number):
    if not isinstance(number, str) or not re.fullmatch(VERSION_PATTERN, number):
        raise ValueError("Invalid release version.")
    return tuple(map(int, number.split(".")))


def github_json(endpoint, *, body=None, token=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"Camera-Wall/{CURRENT_VERSION}",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    request = Request(GITHUB_API + endpoint, headers=headers, data=data)
    with urlopen(request, timeout=12) as response:
        payload = response.read(MAX_RELEASE_RESPONSE + 1)
    if len(payload) > MAX_RELEASE_RESPONSE:
        raise ValueError("GitHub response exceeds the size limit.")
    result = json.loads(payload)
    if not isinstance(result, dict):
        raise ValueError("Invalid response from GitHub.")
    return result


def release_from_metadata(data):
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise ValueError("The latest GitHub release has an invalid tag.")
    version = tag[1:]
    if version_tuple(version) <= version_tuple(CURRENT_VERSION):
        return None
    if data.get("draft") or data.get("prerelease"):
        raise ValueError("The release is not marked stable.")
    package = f"Camera_Wall-{version}.zip"
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise ValueError("The release has no asset list.")
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("name") != package:
            continue
        digest = asset.get("digest")
        size = asset.get("size")
        if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or type(size) is not int or not 0 < size <= MAX_PACKAGE):
            raise ValueError("The update asset has an invalid checksum or size.")
        return Release(version, package, digest.removeprefix("sha256:"))
    raise ValueError("The release is missing its Camera Wall update ZIP.")


def latest_github_update():
    return release_from_metadata(github_json("/releases/latest"))


def download_github_update(release):
    url = f"{GITHUB_PAGE}/releases/download/v{release.version}/{release.package}"
    with urlopen(Request(url, headers={"User-Agent": f"Camera-Wall/{CURRENT_VERSION}"}), timeout=20) as response:
        contents = response.read(MAX_PACKAGE + 1)
    if len(contents) > MAX_PACKAGE:
        raise ValueError("The downloaded update exceeds the size limit.")
    return contents


def submit_bug_report(title, body, token):
    report = github_json("/issues", body={"title": title, "body": body}, token=token)
    number = report.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("GitHub did not return an issue number.")
    return number


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as output:
        output.write(text)
        temporary = Path(output.name)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def startup_updates_enabled():
    try:
        return STARTUP_FILE.read_text(encoding="utf-8").strip() != "off"
    except FileNotFoundError:
        return True


def stage_package(contents, release):
    if version_tuple(release.version) <= version_tuple(CURRENT_VERSION):
        raise ValueError("Camera Wall is already up to date.")
    if hashlib.sha256(contents).hexdigest() != release.sha256:
        raise ValueError("The downloaded update did not match the release checksum.")

    STATE.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="install-", dir=STATE))
    try:
        with zipfile.ZipFile(io.BytesIO(contents)) as archive:
            unpacked = 0
            names = set()
            for item in archive.infolist():
                if item.filename == "CameraWall/" and item.is_dir():
                    continue
                prefix, _, name = item.filename.partition("/")
                if prefix != "CameraWall" or "/" in name or name in names:
                    raise ValueError("The release archive contains an unexpected path.")
                names.add(name)
                if name not in FILES:
                    # Permanent launcher and installer files belong to the first-run ZIP.
                    # Only known application files are written to the new version folder.
                    continue
                unpacked += item.file_size
                if unpacked > MAX_PACKAGE:
                    raise ValueError("The unpacked release is larger than Camera Wall accepts.")
                payload = archive.read(item)
                if name.endswith(".py"):
                    compile(payload, name, "exec")
                (staging / name).write_bytes(payload)
        if not REQUIRED_FILES.issubset(names):
            raise ValueError("The release is missing required application files.")
        metadata = json.loads((staging / "version.json").read_text(encoding="utf-8"))
        if metadata.get("version") != release.version or metadata.get("bootstrap") != 1:
            raise ValueError("The package version or launcher requirement does not match.")
        return staging
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


@contextmanager
def activation_lock():
    with (STATE / "activation.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def activate(staging, release):
    with activation_lock():
        apply_release(staging, release)


def apply_release(staging, release):
    active = STATE / "current"
    installed = active.read_text(encoding="ascii").strip() if active.is_file() else CURRENT_VERSION
    if version_tuple(release.version) <= max(version_tuple(CURRENT_VERSION), version_tuple(installed)):
        raise ValueError("The selected release is not newer than the running version.")
    destination = STATE / "versions" / release.version
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        shutil.rmtree(destination)
    staging.rename(destination)
    atomic_text(STATE / "current", release.version)
