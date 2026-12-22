"""Detect image motion and save local clips without a second camera connection."""

import hashlib
import heapq
import io
import re
import stat
import subprocess
import threading
import uuid
from collections import deque
from datetime import datetime
from queue import Empty, Full, Queue
from time import monotonic

from PIL import Image, ImageChops, ImageFilter

VIDEO_FPS = 10
PRE_SECONDS = 2
TAIL_SECONDS = 10
MAX_CLIP_SECONDS = 600
ANALYSIS_SIZE = (160, 90)
RECORDING_SIZE = (1280, 720)
SENSITIVITY = {"Low": 0.075, "Normal": 0.025, "High": 0.01}
CHANGE_TABLE = [255 if value >= 24 else 0 for value in range(256)]
CLIP_DATE = "%Y-%m-%d_%H-%M-%S"
CLIP_NAME = re.compile(
    r"(?P<name>[\w-]+)_(?P<date>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_"
    r"[0-9a-f]{8}(?:_cam-(?P<camera>[0-9a-f]{32}))?\.mp4",
    re.IGNORECASE,
)


_NVENC_CACHE = {}
_NVENC_LOCK = threading.Lock()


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


def expired_recordings(folder, cutoff):
    """Find finalized Camera Wall clips older than the local recording cutoff."""
    try:
        for path in folder.iterdir():
            match = CLIP_NAME.fullmatch(path.name)
            if match is None:
                continue
            try:
                recorded_at = datetime.strptime(match["date"], CLIP_DATE)
            except ValueError:
                continue
            if recorded_at >= cutoff:
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISREG(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                yield path
    except FileNotFoundError:
        return


def delete_expired_recordings(folder, cutoff):
    failures = 0
    for path in expired_recordings(folder, cutoff):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            failures += 1
    return failures


def recent_recordings(folder, camera_id, legacy_name, limit=50):
    identity = camera_clip_id(camera_id)

    def matches():
        for path in folder.iterdir():
            match = CLIP_NAME.fullmatch(path.name)
            if match is None:
                continue
            tagged = match["camera"]
            if tagged:
                belongs = tagged.lower() == identity
            else:
                belongs = legacy_name and match["name"].casefold() == legacy_name
            if not belongs or not path.is_file():
                continue
            try:
                recorded_at = datetime.strptime(match["date"], CLIP_DATE)
            except ValueError:
                continue
            yield recorded_at, path

    try:
        return heapq.nlargest(limit, matches(), key=lambda clip: (clip[0], clip[1].name))
    except FileNotFoundError:
        return []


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

    def _open_clip(self, now):
        self.folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime(CLIP_DATE)
        filename = f"{self.name}_{stamp}_{uuid.uuid4().hex[:8]}{self.clip_tag}"
        self.part = self.folder / f".{filename}.part.mp4"
        self.destination = self.folder / f"{filename}.mp4"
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
            self._open_clip(now)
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
