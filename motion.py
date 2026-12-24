"""Detect image motion and save local clips without a second camera connection."""

import hashlib
import heapq
import io
import re
import stat
import struct
import subprocess
import threading
import uuid
from collections import deque
from datetime import datetime
from itertools import chain
from queue import Empty, Full, Queue
from time import monotonic

from PIL import Image, ImageChops, ImageFilter

VIDEO_FPS = 10
PRE_SECONDS = 2
TAIL_SECONDS = 10
MAX_CLIP_SECONDS = 600
ANALYSIS_SIZE = (160, 90)
RECORDING_SIZE = (1280, 720)
RECORDING_PREVIEW_SIZE = (480, 270)
SENSITIVITY = {"Low": 0.075, "Normal": 0.025, "High": 0.01}
CHANGE_TABLE = [255 if value >= 24 else 0 for value in range(256)]
CLIP_DATE = "%Y-%m-%d_%H-%M-%S"
CLIP_NAME = re.compile(
    r"(?P<name>[\w-]+)_(?P<date>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_"
    r"[0-9a-f]{8}(?:_cam-(?P<camera>[0-9a-f]{32}))?\.mp4",
    re.IGNORECASE,
)
CAMERA_FOLDER_NAME = re.compile(r"[\w-]{1,32}--(?P<camera>[0-9a-f]{32})", re.IGNORECASE)


_NVENC_CACHE = {}
_NVENC_LOCK = threading.Lock()
_CAMERA_FOLDER_LOCK = threading.Lock()


def h264_encoder_args(hardware, crf, fps, *, live=False):
    """Build equivalent low-latency H.264 choices; NVENC CQ is not identical to x264 CRF."""
    if hardware:
        args = ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll",
                "-rc", "vbr", "-cq", str(crf), "-b:v", "0", "-bf", "0", "-zerolatency", "1"]
    else:
        args = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf)]
        if live:
            args += ["-tune", "zerolatency", "-sc_threshold", "0"]
    if live:
        args += ["-profile:v", "baseline", "-level", "3.1", "-g", str(fps)]
    return args + ["-pix_fmt", "yuv420p", "-threads", "2"]


def nvenc_available(ffmpeg, *, refresh=False):
    """A registered encoder is not proof it can initialize on this driver/GPU."""
    with _NVENC_LOCK:
        if not refresh and ffmpeg in _NVENC_CACHE:
            return _NVENC_CACHE[ffmpeg]
        try:
            result = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                                     "-f", "lavfi", "-i", "color=s=1280x720:r=30", "-frames:v", "2",
                                     *h264_encoder_args(True, 23, 30, live=True), "-f", "null", "-"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            available = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            available = False
        _NVENC_CACHE[ffmpeg] = available
        return available


def nvenc_failed(ffmpeg):
    with _NVENC_LOCK:
        _NVENC_CACHE[ffmpeg] = False


def camera_slug(name):
    return re.sub(r"[^\w-]+", "-", name).strip("-")[:55] or "camera"


def camera_clip_id(camera_id):
    return hashlib.sha256(camera_id.encode("utf-8")).hexdigest()[:32]


def camera_folder_identity(path):
    match = CAMERA_FOLDER_NAME.fullmatch(path.name)
    if match is None:
        return None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return match["camera"].lower()
    return None


def camera_recording_folders(folder, identity=None):
    try:
        for path in folder.iterdir():
            owner = camera_folder_identity(path)
            if owner is not None and (identity is None or owner == identity):
                yield path, owner
    except FileNotFoundError:
        return


def camera_recording_folder(folder, camera_id, name):
    """Create or reuse the camera's folder, including after a camera rename."""
    identity = camera_clip_id(camera_id)
    preferred = folder / f"{camera_slug(name)[:32]}--{identity}"
    with _CAMERA_FOLDER_LOCK:
        if camera_folder_identity(preferred) == identity:
            return preferred
        existing = min((path for path, _ in camera_recording_folders(folder, identity)), default=None)
        if existing is not None:
            return existing
        preferred.mkdir(parents=True, exist_ok=True)
        if camera_folder_identity(preferred) != identity:
            raise OSError(f"The camera recordings folder is not a regular directory: {preferred}")
        return preferred


def valid_camera_recording_folder(folder, path, camera_id):
    return path.parent == folder and camera_folder_identity(path) == camera_clip_id(camera_id)


def recordings_in(folder):
    try:
        for path in folder.iterdir():
            match = CLIP_NAME.fullmatch(path.name)
            if match is None:
                continue
            try:
                recorded_at = datetime.strptime(match["date"], CLIP_DATE)
            except ValueError:
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISREG(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                yield recorded_at, path, match["name"].casefold(), (match["camera"] or "").lower()
    except FileNotFoundError:
        return


def stored_recordings(folder, identity=None):
    # The root also contains clips created before per-camera folders existed.
    for directory, owner in chain(((folder, None),), camera_recording_folders(folder, identity)):
        for recorded_at, path, slug, tagged in recordings_in(directory):
            if owner is None or tagged == owner:
                yield recorded_at, path, slug, tagged


def expired_recordings(folder, cutoff):
    """Find finalized Camera Wall clips older than the local recording cutoff."""
    for recorded_at, path, _, _ in stored_recordings(folder):
        if recorded_at < cutoff:
            yield path


def delete_expired_recordings(folder, cutoff):
    failures = 0
    for path in expired_recordings(folder, cutoff):
        try:
            path.unlink(missing_ok=True)
            recording_preview_path(path).unlink(missing_ok=True)
        except OSError:
            failures += 1
    return failures


def recent_recordings(folder, camera_id, legacy_name, limit=50):
    identity = camera_clip_id(camera_id)

    def matches():
        for recorded_at, path, slug, tagged in stored_recordings(folder, identity):
            if tagged == identity or (not tagged and slug == legacy_name):
                yield recorded_at, path

    return heapq.nlargest(limit, matches(), key=lambda clip: (clip[0], clip[1].name))


def recording_preview_path(path):
    return path.with_suffix(".preview.jpg")


def mp4_boxes(file, limit):
    """Walk box headers without reading or buffering the video payload."""
    while (start := file.tell()) + 8 <= limit:
        header = file.read(8)
        if len(header) != 8:
            return
        size, kind = struct.unpack(">I4s", header)
        if size == 1:
            extended = file.read(8)
            if len(extended) != 8:
                return
            size = int.from_bytes(extended, "big")
        elif size == 0:
            size = limit - start
        end = start + size
        if not file.tell() <= end <= limit:
            return
        yield kind, end
        file.seek(end)


def recording_details(path):
    """Return MP4 duration in seconds and on-disk bytes for a finalized clip."""
    size = path.stat().st_size
    with path.open("rb") as file:
        for kind, end in mp4_boxes(file, size):
            if kind != b"moov":
                continue
            for child, child_end in mp4_boxes(file, end):
                if child != b"mvhd":
                    continue
                header = file.read(min(32, child_end - file.tell()))
                if len(header) >= 20 and header[0] == 0:
                    timescale, duration = struct.unpack_from(">II", header, 12)
                    unknown = 0xffffffff
                elif len(header) >= 32 and header[0] == 1:
                    timescale, duration = struct.unpack_from(">IQ", header, 20)
                    unknown = 0xffffffffffffffff
                else:
                    break
                return (duration / timescale if timescale and duration != unknown else None), size
    return None, size


def recording_preview(path, ffmpeg, duration):
    preview = recording_preview_path(path)
    try:
        with preview.open("rb") as file:
            data = file.read(262_145)
        if 0 < len(data) <= 262_144:
            return data
    except OSError:
        pass
    if not ffmpeg:
        return None
    # Older clips have no trigger image. Seek past the pre-roll when possible.
    position = min(PRE_SECONDS, max(0, duration - 0.2)) if duration else 0
    width, height = RECORDING_PREVIEW_SIZE
    try:
        result = subprocess.run([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", str(position),
            "-protocol_whitelist", "file,pipe", "-f", "mov", "-i", str(path), "-frames:v", "1",
            "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease", "-an", "-c:v", "mjpeg",
            "-f", "image2pipe", "pipe:1",
        ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


class MotionRecorder:
    def __init__(self, ffmpeg, folder, name, sensitivity, frame_size, *, camera_id=None, fps=VIDEO_FPS, prefer_nvenc=False):
        self.ffmpeg, self.folder, self.frame_size = ffmpeg, folder, frame_size
        self.fps = fps
        self.prefer_nvenc = prefer_nvenc
        self.hardware = False
        self.last_analysis = None
        self.last_encoded = None
        self.next_write = None
        self.name = camera_slug(name)
        self.camera_id = camera_id
        self.clip_tag = f"_cam-{camera_clip_id(camera_id)}" if camera_id is not None else ""
        self.threshold = SENSITIVITY[sensitivity]
        self.pending = Queue(maxsize=4)
        self.stop_event = threading.Event()
        self.reset_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.history = deque(maxlen=PRE_SECONDS * self.fps)
        self.previous = None
        self.motion_count = 0
        self.last_motion = 0
        self.opened = 0
        self.retry_after = 0
        self.error = ""
        self.process = None

    def start(self):
        self.thread.start()

    def submit(self, frame):
        try:
            self.pending.put_nowait((monotonic(), frame))
        except Full:
            pass

    def reset(self):
        self.reset_event.set()

    def close(self):
        self.stop_event.set()
        self.thread.join(4)
        if self.thread.is_alive() and (process := self.process) is not None:
            try:
                process.kill()
            except OSError:
                pass
            self.thread.join(1)

    def _open_clip(self, now, trigger):
        folder = self.folder
        if self.camera_id is not None:
            folder = camera_recording_folder(folder, self.camera_id, self.name)
        else:
            folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime(CLIP_DATE)
        filename = f"{self.name}_{stamp}_{uuid.uuid4().hex[:8]}{self.clip_tag}"
        self.part = folder / f".{filename}.part.mp4"
        self.destination = folder / f"{filename}.mp4"
        preview = trigger.copy()
        preview.thumbnail(RECORDING_PREVIEW_SIZE, Image.Resampling.BILINEAR)
        buffer = io.BytesIO()
        preview.save(buffer, format="JPEG", quality=83)
        self.trigger_preview = buffer.getvalue()
        self.hardware = self.prefer_nvenc and nvenc_available(self.ffmpeg)
        self.process = subprocess.Popen([
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-f", "image2pipe", "-framerate", str(self.fps), "-c:v", "mjpeg", "-i", "pipe:0",
            *h264_encoder_args(self.hardware, 23, self.fps), "-movflags", "+faststart", str(self.part),
        ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.error = ""
        self.opened = now
        self.next_write = None
        self.last_encoded = None
        for stamp, frame in self.history:
            self._write_frame(stamp, frame)
        self.history.clear()

    def _write_frame(self, now, encoded):
        # Preserve wall-clock duration if the bounded queue dropped frames.
        # Limit catch-up to one second; larger stalls are not replayed endlessly.
        if self.next_write is None:
            self.next_write = now
        if now - self.next_write > 1:
            self.next_write = now
        while self.last_encoded is not None and self.next_write + 0.5 / self.fps < now:
            self.process.stdin.write(self.last_encoded)
            self.next_write += 1 / self.fps
        if self.next_write <= now + 0.5 / self.fps:
            self.process.stdin.write(encoded)
            self.next_write += 1 / self.fps
        self.last_encoded = encoded

    def _finish_clip(self):
        process = self.process
        if process is None:
            return
        try:
            try:
                process.stdin.close()
            except OSError:
                pass
            if process.wait(timeout=3) != 0:
                raise OSError("The recording encoder failed.")
            self.part.replace(self.destination)
            pending_preview = recording_preview_path(self.part)
            try:
                pending_preview.write_bytes(self.trigger_preview)
                pending_preview.replace(recording_preview_path(self.destination))
            except OSError:
                pass
            finally:
                try:
                    pending_preview.unlink(missing_ok=True)
                except OSError:
                    pass
        except subprocess.TimeoutExpired as error:
            process.kill()
            process.wait()
            raise OSError("The recording encoder did not finish.") from error
        finally:
            self.process = None
            self.part.unlink(missing_ok=True)

    def _record_failure(self):
        if self.hardware:
            nvenc_failed(self.ffmpeg)
            self.hardware = False
            self.error = "NVIDIA recording encoder failed; subsequent clips will use software."
        else:
            self.error = "Could not save the motion clip. Check the recording folder and FFmpeg."
        self.retry_after = monotonic() + 30
        self.history.clear()

    def _finish_safely(self):
        try:
            self._finish_clip()
        except OSError:
            self._record_failure()

    def _consume(self, now, raw_frame):
        image = Image.frombytes("RGB", self.frame_size, raw_frame)
        # Keep motion sensitivity close to the original 10 Hz behavior,
        # even when video recording is running faster.
        if self.last_analysis is None or now - self.last_analysis >= 0.095:
            self.last_analysis = now
            sample = image.resize(ANALYSIS_SIZE, Image.Resampling.BILINEAR).convert("L")
            sample = sample.filter(ImageFilter.BoxBlur(1))
            if self.previous is not None:
                changed = ImageChops.difference(sample, self.previous).point(CHANGE_TABLE)
                fraction = changed.histogram()[255] / (ANALYSIS_SIZE[0] * ANALYSIS_SIZE[1])
                self.motion_count = self.motion_count + 1 if fraction >= self.threshold else 0
            self.previous = sample
            if self.motion_count >= 2:
                self.last_motion = now
        if now < self.retry_after:
            return
        if self.process is not None and (
            now - self.last_motion >= TAIL_SECONDS or now - self.opened >= MAX_CLIP_SECONDS
        ):
            self._finish_clip()

        if self.process is None and self.last_motion and now - self.last_motion < TAIL_SECONDS:
            self._open_clip(now, image)
        if image.size != RECORDING_SIZE:
            image = image.resize(RECORDING_SIZE, Image.Resampling.BILINEAR)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=86)
        encoded = buffer.getvalue()
        if self.process is not None:
            self._write_frame(now, encoded)
        else:
            self.history.append((now, encoded))
            while self.history and now - self.history[0][0] > PRE_SECONDS:
                self.history.popleft()

    def _run(self):
        try:
            while True:
                if self.reset_event.is_set():
                    self.reset_event.clear()
                    self._finish_safely()
                    self.previous = None
                    self.last_analysis = None
                    self.motion_count = self.last_motion = 0
                    self.history.clear()
                    while not self.pending.empty():
                        self.pending.get_nowait()
                if self.stop_event.is_set() and self.pending.empty():
                    break
                try:
                    now, pixels = self.pending.get(timeout=0.2)
                except Empty:
                    if monotonic() - self.last_motion >= TAIL_SECONDS:
                        self._finish_safely()
                    continue
                try:
                    self._consume(now, pixels)
                except OSError:
                    self._finish_safely()
                    self._record_failure()
        finally:
            self._finish_safely()
