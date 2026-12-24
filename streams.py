"""Camera profiles and independent FFmpeg readers for the desktop dashboard."""

import base64
import hashlib
import ipaddress
import math
import re
import secrets
import subprocess
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import (HTTPDigestAuthHandler, HTTPPasswordMgrWithDefaultRealm,
                            HTTPRedirectHandler, ProxyHandler, Request, build_opener)
from xml.etree import ElementTree as XML

from creality_bridge import find_bridge, open_bridge
from motion import MotionRecorder, SENSITIVITY, VIDEO_FPS, h264_encoder_args, nvenc_available, nvenc_failed

GRID_SIZE = (1280, 720)
FOCUS_SIZE = (1920, 1080)
DESKTOP_PREVIEW_DELAY = 0.5
CONNECT_TIMEOUT = 12
WEBRTC_CONNECT_TIMEOUT = 25
STALL_TIMEOUT = 8
RETRY_DELAY = 5
BITRATE_SAMPLE_SECONDS = 1
BITRATE_STALE_SECONDS = 3
PACKET_STATS_OUTPUT = [
    "-map", "0:v:0", "-c:v", "copy", "-an", "-sn", "-dn",
    "-f", "framecrc", "-flush_packets", "1", "pipe:2",
]
PACKET_SIZE = re.compile(rb"^0,\s*-?\d+,\s*-?\d+,\s*-?\d+,\s*(\d+),\s*0x")

TAPO = "Tapo"
CREALITY = "Creality K1 / K1C / K1 Max"
FLASHFORGE = "FlashForge Creator 5 Pro"
ANDROID = "Android phone · IP Webcam"
CUSTOM = "Custom stream URL"
DEMO = "Demo"
TAPO_STREAMS = {
    "Main lens · high (stream1)": "stream1",
    "Main lens · low (stream2)": "stream2",
    "Telephoto · high (stream6)": "stream6",
    "Telephoto · low (stream7)": "stream7",
}
CREALITY_WEBRTC = "K1 Max WebRTC · requires go2rtc"
CREALITY_PATHS = {
    "Direct camera · port 8080": ":8080/?action=stream",
    "Fluidd proxy · port 4408": ":4408/webcam/?action=stream",
    "Mainsail proxy · port 4409": ":4409/webcam/?action=stream",
    CREALITY_WEBRTC: ":8000/call/webrtc_local",
}
PROFILES = {TAPO: TAPO_STREAMS, CREALITY: CREALITY_PATHS}
DEMO_FILTERS = {
    "tapo": "testsrc2=size=640x360:rate=10",
    "printer": "smptebars=size=640x360:rate=10,drawbox=x=0:y=160:w=640:h=35:color=white@0.6:t=fill:enable='lt(mod(t,3),1.5)'",
}

SOAP = "http://www.w3.org/2003/05/soap-envelope"
ONVIF_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
ONVIF_MEDIA = "http://www.onvif.org/ver10/media/wsdl"
ONVIF_PTZ = "http://www.onvif.org/ver20/ptz/wsdl"
ONVIF_SCHEMA = "http://www.onvif.org/ver10/schema"
ONVIF_DEVICE_PATH = "/onvif/device_service"
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
WSS_PROFILE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"


class OnvifError(ValueError):
    pass


class NoOnvifRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class OnvifPanTilt:
    """Local ONVIF Media and PTZ requests for the existing Tapo camera account."""

    @classmethod
    def discover(cls, address, username, password):
        client = cls(address, username, password)
        capabilities = client.request(ONVIF_DEVICE_PATH, ONVIF_DEVICE, "GetCapabilities",
                                      {"Category": "All"})
        media = client.service_path(capabilities.findtext("./{*}Capabilities/{*}Media/{*}XAddr"))
        ptz = client.service_path(capabilities.findtext("./{*}Capabilities/{*}PTZ/{*}XAddr"))
        if not media or not ptz:
            return None
        profiles = client.request(media, ONVIF_MEDIA, "GetProfiles")
        checked = set()
        for profile in profiles.findall("./{*}Profiles"):
            config = profile.find("./{*}PTZConfiguration")
            profile_token = profile.get("token")
            config_token = config.get("token") if config is not None else None
            if not profile_token or not config_token or config_token in checked:
                continue
            checked.add(config_token)
            options = client.request(ptz, ONVIF_PTZ, "GetConfigurationOptions",
                                     {"ConfigurationToken": config_token})
            for operation, field in (("RelativeMove", "RelativePanTiltTranslationSpace"),
                                     ("ContinuousMove", "ContinuousPanTiltVelocitySpace")):
                for space in options.findall(f"./{{*}}PTZConfigurationOptions/{{*}}Spaces/{{*}}{field}"):
                    axes = client.pan_tilt_space(space)
                    if axes is not None:
                        client.ptz_path, client.profile_token = ptz, profile_token
                        client.operation, client.axes = operation, axes
                        client.space = space.findtext("./{*}URI")
                        client.set_pan_direction()
                        return client
        return None

    def __init__(self, address, username, password):
        self.origin = f"http://{format_host(address)}:2020"
        self.username, self.password = username, password
        self.pan_sign = 1
        credentials = HTTPPasswordMgrWithDefaultRealm()
        credentials.add_password(None, self.origin, username, password)
        self.opener = build_opener(ProxyHandler({}), NoOnvifRedirect(), HTTPDigestAuthHandler(credentials))

    def set_pan_direction(self):
        try:
            info = self.request(ONVIF_DEVICE_PATH, ONVIF_DEVICE, "GetDeviceInformation")
        except (OSError, ValueError):
            return
        model = info.findtext("./{*}Model", "")
        # The C220 reports pan movement opposite to the view shown on the tile.
        if re.search(r"(?<![a-z0-9])C220(?![a-z0-9])", model, re.IGNORECASE):
            self.pan_sign = -1

    @staticmethod
    def service_path(endpoint):
        # Treat advertised addresses as paths. Credentials stay with the saved camera.
        parsed = urlsplit(endpoint or "")
        if parsed.scheme in ("http", "https") and parsed.path.startswith("/onvif/"):
            return parsed.path
        return None

    @staticmethod
    def pan_tilt_space(space):
        try:
            axes = tuple(tuple(float(space.findtext(f"./{{*}}{axis}Range/{{*}}{limit}"))
                               for limit in ("Min", "Max")) for axis in ("X", "Y"))
        except (TypeError, ValueError):
            return None
        if all(math.isfinite(low) and math.isfinite(high) and low < 0 < high for low, high in axes):
            return axes
        return None

    def request(self, path, namespace, operation, fields=None, vector=None):
        envelope = XML.Element(f"{{{SOAP}}}Envelope")
        header = XML.SubElement(envelope, f"{{{SOAP}}}Header")
        security = XML.SubElement(header, f"{{{WSSE}}}Security")
        token = XML.SubElement(security, f"{{{WSSE}}}UsernameToken")
        created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        nonce = secrets.token_bytes(16)
        # WS-Security UsernameToken PasswordDigest as required by ONVIF devices.
        digest = hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()
        XML.SubElement(token, f"{{{WSSE}}}Username").text = self.username
        password = XML.SubElement(token, f"{{{WSSE}}}Password",
                                  Type=WSS_PROFILE + "username-token-profile-1.0#PasswordDigest")
        password.text = base64.b64encode(digest).decode("ascii")
        nonce_element = XML.SubElement(token, f"{{{WSSE}}}Nonce",
                                       EncodingType=WSS_PROFILE + "soap-message-security-1.0#Base64Binary")
        nonce_element.text = base64.b64encode(nonce).decode("ascii")
        XML.SubElement(token, f"{{{WSU}}}Created").text = created
        body = XML.SubElement(envelope, f"{{{SOAP}}}Body")
        command = XML.SubElement(body, f"{{{namespace}}}{operation}")
        for key, value in (fields or {}).items():
            XML.SubElement(command, f"{{{namespace}}}{key}").text = value
        if vector is not None:
            field, x, y = vector
            pan_tilt = XML.SubElement(command, f"{{{namespace}}}{field}")
            coordinates = {"x": f"{x:.6g}", "y": f"{y:.6g}"}
            if self.space:
                coordinates["space"] = self.space
            XML.SubElement(pan_tilt, f"{{{ONVIF_SCHEMA}}}PanTilt", coordinates)
            if operation == "ContinuousMove":
                XML.SubElement(command, f"{{{namespace}}}Timeout").text = "PT1S"
        request = Request(self.origin + path, XML.tostring(envelope, encoding="utf-8", xml_declaration=True),
                          {"Content-Type": f'application/soap+xml; charset=utf-8; action="{namespace}/{operation}"'})
        try:
            with self.opener.open(request, timeout=3) as response:
                data = response.read(1_048_577)
        except HTTPError as error:
            error.close()
            raise OnvifError(f"Camera rejected the ONVIF request (HTTP {error.code}).") from error
        except HTTPException as error:
            raise OnvifError("The camera interrupted the ONVIF request.") from error
        if len(data) > 1_048_576:
            raise OnvifError("The ONVIF response exceeded the size limit.")
        try:
            text = data.decode("utf-8")
            if "<!DOCTYPE" in text:
                raise OnvifError("The camera returned an unsupported XML document.")
            envelope = XML.fromstring(text)
        except (UnicodeError, XML.ParseError) as error:
            raise OnvifError("The camera returned an unreadable ONVIF response.") from error
        response = envelope.find(f"{{{SOAP}}}Body/{{{namespace}}}{operation}Response")
        if response is None:
            raise OnvifError("The camera did not confirm the ONVIF request.")
        return response

    def nudge(self, direction):
        x, y = {"left": (-1, 0), "right": (1, 0), "up": (0, 1), "down": (0, -1)}[direction]
        x *= self.pan_sign
        fields = {"ProfileToken": self.profile_token}
        relative = self.operation == "RelativeMove"
        strength = 0.08 if relative else 0.45
        x, y = (strength * (high if sign > 0 else low) if sign else 0
                for sign, (low, high) in zip((x, y), self.axes))
        vector = ("Translation" if relative else "Velocity", x, y)
        if relative:
            self.request(self.ptz_path, ONVIF_PTZ, self.operation, fields, vector)
        else:
            try:
                self.request(self.ptz_path, ONVIF_PTZ, self.operation, fields, vector)
                sleep(0.35)
            finally:
                self.request(self.ptz_path, ONVIF_PTZ, "Stop", {**fields, "PanTilt": "true", "Zoom": "false"})


def format_host(value):
    """Accept a raw hostname, IPv4 address, or bracketed/unbracketed IPv6."""
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        address = ipaddress.ip_address(value)
        return f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9.])?", value):
            return value
        raise ValueError("Enter the device IP address or hostname, without a port or path.") from None


def validate_url(value):
    if not value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Enter a complete URL without spaces. Encode any spaces as %20.")
    try:
        url = urlsplit(value)
        port = url.port
        host = url.hostname
    except ValueError:
        raise ValueError("Check the stream URL and port.") from None
    if url.scheme not in ("http", "https", "rtsp") or not host:
        raise ValueError("Use a direct http://, https://, or rtsp:// stream URL.")
    if url.username is not None or url.password is not None:
        raise ValueError("Enter credentials in the username and password fields below.")
    if url.fragment or "\\" in value or port == 0:
        raise ValueError("Check the stream URL. Use a valid port and omit any # fragment.")
    format_host(host)
    return url.scheme + "://" + value.split("://", 1)[1]


def phone_stream_url(address):
    """Turn the IP Webcam server address into its direct MJPEG video URL."""
    if "://" not in address:
        try:
            host = f"[{ipaddress.IPv6Address(address)}]"
        except ValueError:
            host = address
        address = f"http://{host}"
    parts = urlsplit(validate_url(address))
    if parts.scheme not in ("http", "https") or parts.path.rstrip("/") not in ("", "/video") or parts.query:
        raise ValueError("Enter the IP Webcam server address, with an optional /video path.")
    netloc = f"{format_host(parts.hostname)}:{parts.port or 8080}"
    return urlunsplit((parts.scheme, netloc, "/video", "", ""))


@dataclass(frozen=True)
class Camera:
    id: str
    name: str
    kind: str
    address: str
    profile: str = ""
    username: str = ""
    sharpen: bool = False
    denoise: bool = False
    motion_recording: bool = False
    motion_sensitivity: str = "Normal"
    group: str = ""

    @property
    def group_name(self):
        return self.group or {TAPO: "Security", CREALITY: "Printers", FLASHFORGE: "Printers"}.get(
            self.kind, "Ungrouped"
        )

    @property
    def uses_creality_bridge(self):
        return self.kind == CREALITY and self.profile == CREALITY_WEBRTC

    def url(self, password=""):
        if self.kind == TAPO:
            url = f"rtsp://{format_host(self.address)}:554/{TAPO_STREAMS[self.profile]}"
        elif self.kind == CREALITY:
            url = f"http://{format_host(self.address)}{CREALITY_PATHS[self.profile]}"
        elif self.kind == FLASHFORGE:
            url = f"http://{format_host(self.address)}:8080/?action=stream"
        elif self.kind == ANDROID:
            url = phone_stream_url(self.address)
        elif self.kind == CUSTOM:
            url = validate_url(self.address)
        else:
            raise ValueError("Unknown camera type.")
        if self.uses_creality_bridge and self.username:
            raise ValueError("Leave the username and password blank for the K1 Max WebRTC profile.")
        if self.username:
            scheme, remainder = url.split("://", 1)
            auth = f"{quote(self.username, safe='')}:{quote(password, safe='')}"
            return f"{scheme}://{auth}@{remainder}"
        return url


def ffmpeg_command(ffmpeg, camera, password="", frame_size=GRID_SIZE, *, stream_url=None, fps=VIDEO_FPS):
    command = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-filter_threads", "1"]
    if camera.kind == DEMO:
        command += ["-re", "-f", "lavfi", "-i", DEMO_FILTERS[camera.address]]
    else:
        url = stream_url or camera.url(password)
        command += [
            "-protocol_whitelist", "http,https,tcp,tls,rtp,udp,crypto",
            "-probesize", "131072", "-analyzeduration", "1000000",
        ]
        if url.startswith("rtsp://"):
            timeout_us = "20000000" if camera.uses_creality_bridge else "8000000"
            command += ["-rtsp_transport", "tcp", "-timeout", timeout_us]
        else:
            command += ["-rw_timeout", "8000000"]
        if camera.uses_creality_bridge or camera.kind in (ANDROID, FLASHFORGE):
            command += ["-use_wallclock_as_timestamps", "1"]
        command += ["-threads", "2", "-i", url]
    width, height = frame_size
    filters = [
        f"fps={fps}",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos",
    ]
    if camera.denoise:
        filters.append("hqdn3d=1.5:1.2:2.0:1.5")
    if camera.sharpen:
        filters.append("unsharp=5:5:0.3:5:5:0")
    filters += [f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2", "setsar=1"]
    command += [
        "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", ",".join(filters),
        "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo", "pipe:1",
    ]
    if camera.kind != DEMO:
        # Measure compressed source packets alongside the preview without reconnecting.
        command += PACKET_STATS_OUTPUT
    return command


def stop_process(process):
    try:
        process.kill()
    except OSError:
        pass


class Feed:
    """Own one decoder and publish current frames with optional desktop buffering."""

    def __init__(self, ffmpeg, camera, password, frame_size=GRID_SIZE, recording_folder=None, *, fps=VIDEO_FPS, recording_fps=VIDEO_FPS, prefer_nvenc=False):
        self.frame_size = frame_size
        self.fps = fps
        self.recording_fps = min(recording_fps, fps)
        self.recording_phase = fps - self.recording_fps
        self.ffmpeg = ffmpeg
        self.camera = camera
        self.command = (None if camera.uses_creality_bridge
                        else ffmpeg_command(ffmpeg, camera, password, frame_size, fps=fps))
        self.demo = camera.kind == DEMO
        self.recorder = None
        if camera.motion_recording and recording_folder is not None and not self.demo:
            sensitivity = camera.motion_sensitivity
            self.recorder = MotionRecorder(ffmpeg, recording_folder, camera.name,
                                           sensitivity if sensitivity in SENSITIVITY else "Normal",
                                           frame_size, camera_id=camera.id, fps=self.recording_fps, prefer_nvenc=prefer_nvenc)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.frame = None
        self.sequence = 0
        self.preview_rate = 0
        self.preview_phase = 0
        self.preview_frames = deque()
        self.preview_frame = (0, None)
        self.preview_playing = False
        self.status = "Connecting"
        self.detail = "Waiting for the first frame."
        self.last_frame = None
        self.bitrate = None
        self.bitrate_sampled_at = 0
        self.process = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stop_event.set()
        with self.lock:
            if self.process is not None:
                stop_process(self.process)

    def snapshot(self):
        with self.lock:
            return self.status, self.detail, self.sequence, self.frame

    def set_preview_rate(self, fps):
        with self.lock:
            fps = min(fps, self.fps)
            if fps == self.preview_rate:
                return
            self.preview_rate = fps
            self.preview_phase = self.fps - fps
            # Leave room for a playout frame and a short delivery burst.
            self.preview_frames = deque(maxlen=math.ceil(fps * DESKTOP_PREVIEW_DELAY) + 2)
            self.preview_frame = (self.sequence, None)
            self.preview_playing = False

    def desktop_snapshot(self, now):
        with self.lock:
            if not self.preview_rate:
                return self.status, self.detail, self.sequence, self.frame
            cutoff = now - DESKTOP_PREVIEW_DELAY
            if not self.preview_frames:
                self.preview_playing = False
            elif self.preview_playing or self.preview_frames[0][0] <= cutoff:
                # Consume at the display rate after filling the buffer. Skip stale
                # frames when the UI falls behind to avoid accumulating latency.
                while len(self.preview_frames) > 1 and self.preview_frames[1][0] <= cutoff:
                    self.preview_frames.popleft()
                _, sequence, frame = self.preview_frames.popleft()
                self.preview_frame = (sequence, frame)
                self.preview_playing = True
            sequence, frame = self.preview_frame
            detail = "Buffering preview…" if frame is None and self.frame is not None else self.detail
            return self.status, detail, sequence, frame

    def video_bitrate(self):
        with self.lock:
            if self.status == "Live" and monotonic() - self.bitrate_sampled_at <= BITRATE_STALE_SECONDS:
                return self.bitrate
            return None

    def _state(self, status, detail):
        with self.lock:
            self.status, self.detail = status, detail
            self.frame = self.last_frame = None
            self.preview_frames.clear()
            self.preview_frame = (self.sequence, None)
            self.preview_phase = self.fps - self.preview_rate
            self.preview_playing = False
            self.bitrate = None
            self.bitrate_sampled_at = 0

    def _run(self):
        if self.recorder:
            self.recorder.start()
        try:
            self._play()
        finally:
            if self.recorder:
                self.recorder.close()

    def _play(self):
        if self.command is not None:
            self._decode(self.command)
            return
        executable = find_bridge()
        if not executable:
            self._state("Unavailable", "Put go2rtc.exe next to the launcher, then click Retry. See README.md.")
            return
        last_failure = "Starting the K1 Max WebRTC bridge."
        while not self.stop_event.is_set():
            self._state("Connecting", last_failure)
            try:
                with open_bridge(executable, self.camera.url(), self.stop_event) as (stream_url, error_since):
                    if stream_url is None:
                        return
                    command = ffmpeg_command(self.ffmpeg, self.camera, frame_size=self.frame_size,
                                             stream_url=stream_url, fps=self.fps)
                    last_failure = self._decode(command, error_since, last_failure)
            except OSError:
                self._state("Unavailable", "Could not start go2rtc. Use version 1.9.10 or later.")
                return
            if last_failure is None:
                return
            self.stop_event.wait(RETRY_DELAY)

    def _decode(self, command, bridge_error_since=None, connecting_detail="Waiting for the first frame."):
        connect_timeout = WEBRTC_CONNECT_TIMEOUT if bridge_error_since else CONNECT_TIMEOUT
        while not self.stop_event.is_set():
            attempt_started = monotonic()
            self._state("Connecting", connecting_detail)
            try:
                process = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, bufsize=0,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                self._state("Unavailable", "Could not start FFmpeg. Check Setup.")
                return

            with self.lock:
                self.process = process
                if self.stop_event.is_set():
                    stop_process(process)

            ended = threading.Event()
            stats_error = threading.Event()
            errors = set()
            deadline_reason = []

            def read_errors():
                sample_started = None
                packet_bytes = 0
                for line in process.stderr:
                    packet = PACKET_SIZE.match(line)
                    if packet:
                        now = monotonic()
                        if sample_started is None:
                            sample_started = now
                            continue
                        packet_bytes += int(packet[1])
                        elapsed = now - sample_started
                        if elapsed >= BITRATE_SAMPLE_SECONDS:
                            with self.lock:
                                self.bitrate = round(packet_bytes * 8 / elapsed)
                                self.bitrate_sampled_at = now
                            sample_started, packet_bytes = now, 0
                        continue
                    lower = line.lower()
                    if any(marker in lower for marker in (
                        b"/framecrc @", b"[framecrc @", b"output format 'framecrc'",
                    )):
                        stats_error.set()
                    elif b"401 unauthorized" in lower or b"403 forbidden" in lower:
                        errors.add("Check the camera account and password.")
                    elif b"404 not found" in lower:
                        errors.add("Check the camera profile or stream path.")
                    elif b"connection refused" in lower:
                        errors.add("The device refused the connection. Check its address and port.")

            def watchdog():
                started = monotonic()
                while not ended.wait(0.25):
                    with self.lock:
                        last_frame = self.last_frame
                    if last_frame is None and monotonic() - started > connect_timeout:
                        deadline_reason.append("No frames arrived. Check the device and stream settings.")
                    elif last_frame is not None and monotonic() - last_frame > STALL_TIMEOUT:
                        deadline_reason.append("The feed stopped sending frames.")
                    if self.stop_event.is_set() or deadline_reason:
                        stop_process(process)
                        return

            guard = threading.Thread(target=watchdog, daemon=True)
            log_reader = threading.Thread(target=read_errors, daemon=True)
            guard.start()
            log_reader.start()
            buffer = bytearray(self.frame_size[0] * self.frame_size[1] * 3)
            try:
                while not self.stop_event.is_set():
                    remaining = memoryview(buffer)
                    while remaining:
                        length = process.stdout.readinto(remaining)
                        if not length:
                            break
                        remaining = remaining[length:]
                    if remaining:
                        break
                    frame = bytes(buffer)
                    with self.lock:
                        self.frame = frame
                        self.sequence += 1
                        self.last_frame = monotonic()
                        self.status = "Demo" if self.demo else "Live"
                        self.detail = ""
                        if self.preview_rate:
                            self.preview_phase += self.preview_rate
                            if self.preview_phase >= self.fps:
                                self.preview_phase -= self.fps
                                self.preview_frames.append((self.last_frame, self.sequence, frame))
                    if self.recorder:
                        self.recording_phase += self.recording_fps
                        if self.recording_phase >= self.fps:
                            self.recording_phase -= self.fps
                            self.recorder.submit(frame)
            except OSError:
                pass
            finally:
                ended.set()
                stop_process(process)
                process.wait()
                guard.join()
                log_reader.join()
                process.stdout.close()
                process.stderr.close()
                with self.lock:
                    self.process = None

            if self.stop_event.is_set():
                return
            if self.recorder:
                self.recorder.reset()
            if stats_error.is_set() and command[-len(PACKET_STATS_OUTPUT):] == PACKET_STATS_OUTPUT:
                command = command[:-len(PACKET_STATS_OUTPUT)]
                continue
            reason = next(iter(sorted(errors)), None)
            if bridge_error_since:
                detail = bridge_error_since(attempt_started)
                if detail:
                    reason = f"go2rtc: {detail}"
                elif self.last_frame is None:
                    reason = "WebRTC delivered no frames. Check TCP port 8000 and the printer firmware."
            if reason is None:
                reason = next(iter(deadline_reason), "The stream ended or could not be opened.")
            self._state("Retrying", f"{reason} Retrying in {RETRY_DELAY}s.")
            if bridge_error_since:
                return reason
            self.stop_event.wait(RETRY_DELAY)


# Mobile viewer uses the existing decoded frames. Keep this in an updateable
# module so installations with older update launchers can receive it.
MOBILE_PORT = 8765
MOBILE_QUALITIES = {"low": (320, 180, 45), "balanced": (640, 360, 65), "high": (960, 540, 78), "full": (1280, 720, 85)}
MOBILE_FRAME_RATES = (1, 2, 5, 8, 10, 15, 20, 30)
DESKTOP_FRAME_RATES = (5, 10, 15, 20, 30)


def mobile_stream_options(query, max_fps=30):
    quality = query.get("quality", ["balanced"])[0]
    width, height, default_jpeg = MOBILE_QUALITIES.get(quality, MOBILE_QUALITIES["balanced"])
    def number(key, allowed, default):
        try:
            value = int(query.get(key, [""])[0])
            return value if value in allowed else default
        except (TypeError, ValueError):
            return default
    fps = min(number("fps", MOBILE_FRAME_RATES, 5), max_fps)
    jpeg = number("jpeg", (45, 65, 78, 85, 95), default_jpeg)
    crf = number("crf", (18, 20, 23, 26, 30), 38 - default_jpeg // 4)
    bitrate = number("bitrate", (300, 600, 1000, 1500, 2500), 0) * 1000
    cap = number("cap", (150, 250, 400, 600, 900, 1200, 1800, 2500), 0)
    return (width, height, jpeg, crf, bitrate, cap), fps


def mobile_image(feed, frame, size):
    from PIL import Image
    image = Image.frombytes("RGB", feed.frame_size, frame)
    image.thumbnail(size)
    return image


class MobileRTCError(Exception):
    """A safe diagnostic suitable for the authenticated mobile viewer."""


def tailnet_viewer_address(forwarded, login, executable):
    """Resolve the Serve proxy's last forwarded address to the authorized user."""
    import json
    tailnet = ipaddress.ip_network("100.64.0.0/10")
    try:
        address = ipaddress.ip_address(forwarded.split(",")[-1].strip())
        if address not in tailnet:
            return None
        result = subprocess.run([executable, "whois", "--json", str(address)],
                                capture_output=True, text=True, timeout=5,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            return None
        data = json.loads(result.stdout)
        if data.get("UserProfile", {}).get("LoginName", "").casefold() == login:
            return str(address)
    except (ValueError, OSError, TypeError, AttributeError, subprocess.SubprocessError):
        pass
    return None


def private_stun_reply(data, address):
    """Minimal RFC 8489 Binding response; never relays traffic or reveals other peers."""
    import struct
    import zlib
    cookie = 0x2112A442
    if len(data) < 20 or len(data) > 512:
        return None
    kind, length, magic = struct.unpack("!HHI", data[:8])
    if kind != 1 or magic != cookie or length != len(data) - 20 or length % 4:
        return None
    ip, port = address
    mapped = struct.pack("!HHBBHI", 0x0020, 8, 0, 1, port ^ (cookie >> 16),
                         int(ipaddress.IPv4Address(ip)) ^ cookie)
    response = struct.pack("!HHI", 0x0101, len(mapped) + 8, cookie) + data[8:20] + mapped
    return response + struct.pack("!HHI", 0x8028, 4, zlib.crc32(response) ^ 0x5354554E)


class PrivateMobileStun:
    """Temporary tailnet-only STUN socket authorized by the existing HTTPS viewer."""
    def __init__(self, address):
        import socket
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.socket.bind((address, 0))
            self.socket.settimeout(.5)
        except OSError:
            self.socket.close()
            raise
        self.address, self.port = self.socket.getsockname()
        self.lock = threading.Lock()
        self.allowed = {}
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def allow(self, viewer):
        now = monotonic()
        with self.lock:
            self.allowed = {ip: state for ip, state in self.allowed.items() if state[0] > now}
            if viewer not in self.allowed and len(self.allowed) >= 8:
                raise MobileRTCError("Private STUN viewer limit reached.")
            self.allowed[viewer] = (now + 60, 60)
        return "stun:" + self.address + ":" + str(self.port)

    def run(self):
        while not self.closed.is_set():
            try:
                data, address = self.socket.recvfrom(513)
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                with self.lock:
                    expires, remaining = self.allowed.get(address[0], (0, 0))
                    if expires <= monotonic() or remaining <= 0:
                        continue
                    self.allowed[address[0]] = (expires, remaining - 1)
                response = private_stun_reply(data, address)
                if response is not None:
                    self.socket.sendto(response, address)
            except (OSError, ValueError):
                pass

    def close(self):
        self.closed.set()
        self.socket.close()


def filter_mobile_ice_offer(sdp, viewer=None):
    """Keep UDP candidates on the verified viewer's tailnet IP, never arbitrary LAN addresses."""
    lines = []
    offered = accepted = rewritten = 0
    seen = set()
    original_lines = sdp.splitlines()
    # Prefer exact tailnet reflexive candidates over guessed host mappings at the same port.
    exact_ports = {fields[5] for line in original_lines if line.startswith("a=candidate:")
                   for fields in [line.split()] if len(fields) >= 8 and fields[2].lower() == "udp"
                   and fields[4] == viewer and fields[7] == "srflx"}
    for line in original_lines:
        if line.startswith("a=candidate:"):
            offered += 1
            fields = line.split()
            try:
                if not viewer or fields[2].lower() != "udp" or fields[1] != "1":
                    continue
                if len(fields) < 8 or fields[6] != "typ" or fields[7] not in ("host", "srflx"):
                    continue
                if fields[7] == "srflx" and fields[4] != viewer:
                    continue
                if fields[7] == "host" and fields[5] in exact_ports:
                    continue
                port = int(fields[5])
                if not 1 <= port <= 65535 or port in seen:
                    continue
                # mDNS or physical-interface host candidates can use the same
                # socket port through the authenticated Tailscale device.
                original = fields[4]
                if original != viewer:
                    rewritten += 1
                seen.add(port)
                fields[4] = viewer
                # Exclude optional extensions that may contain LAN addresses.
                line = " ".join(fields[:8])
                accepted += 1
            except (ValueError, IndexError):
                continue
        elif line == "a=end-of-candidates":
            continue
        lines.append(line)
    return "\r\n".join(lines) + "\r\n", offered, accepted, rewritten


class MobileRTC:
    """Optional encrypted peer transport; bind ICE only to the desktop's tailnet IP."""
    def __init__(self, owner):
        import asyncio
        self.owner = owner
        self.loop = asyncio.new_event_loop()
        self.peers = set()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def offer(self, camera_id, sdp, options, fps, forwarded):
        import asyncio
        future = asyncio.run_coroutine_threadsafe(self._offer(camera_id, sdp, options, fps, forwarded), self.loop)
        try:
            return future.result(timeout=20)
        except BaseException:
            future.cancel()
            raise

    async def _offer(self, camera_id, sdp, options, fps, forwarded):
        import asyncio
        import os
        import shutil
        from fractions import Fraction
        from pathlib import Path
        from aiortc import RTCPeerConnection, RTCConfiguration, RTCSessionDescription, VideoStreamTrack
        from aiortc.mediastreams import MediaStreamError
        from av import VideoFrame
        import aioice.ice
        executable = shutil.which("tailscale") or str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe")
        result = await asyncio.to_thread(subprocess.run, [executable, "ip", "-4"], capture_output=True, text=True, timeout=5,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        address = str(ipaddress.IPv4Address(result.stdout.strip()))
        tailnet = ipaddress.ip_network("100.64.0.0/10")
        if ipaddress.ip_address(address) not in tailnet or self.owner.closed.is_set():
            raise MobileRTCError("WebRTC: desktop Tailscale IPv4 unavailable.")
        viewer = await asyncio.to_thread(tailnet_viewer_address, forwarded, self.owner.login, executable)
        if not viewer:
            raise MobileRTCError("WebRTC: viewer Tailscale address could not be verified.")
        sdp, offered, accepted, rewritten = filter_mobile_ice_offer(sdp, viewer)
        if not accepted:
            raise MobileRTCError("WebRTC: browser offered no usable UDP host candidates.")
        if len(self.peers) >= 6:
            raise MobileRTCError("WebRTC: peer limit reached; wait and retry.")
        owner = self.owner

        class Track(VideoStreamTrack):
            def __init__(self):
                super().__init__()
                self.started = monotonic()
                self.next_frame = self.started
                self.sender = None
                self.bitrate_applied = False

            async def recv(self):
                if options[4] and not self.bitrate_applied and self.sender is not None:
                    encoder = getattr(self.sender, "_RTCRtpSender__encoder", None)
                    if encoder is not None:
                        if hasattr(encoder, "target_bitrate"):
                            encoder.target_bitrate = options[4]
                        self.bitrate_applied = True
                await asyncio.sleep(max(0, self.next_frame - monotonic()))
                self.next_frame = max(self.next_frame + 1 / fps, monotonic())
                with owner.lock:
                    feed = owner.feeds.get(camera_id)
                if not feed or owner.closed.is_set() or feed.stop_event.is_set():
                    raise MediaStreamError
                status, _, _, frame = feed.snapshot()
                if status != "Live" or frame is None:
                    raise MediaStreamError
                image = mobile_image(feed, frame, options[:2])
                # Encoder dimensions must be even.
                image = image.resize((max(2, image.width // 2 * 2), max(2, image.height // 2 * 2)))
                result = VideoFrame.from_image(image)
                result.pts = int((monotonic() - self.started) * 90000)
                result.time_base = Fraction(1, 90000)
                return result

        peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.peers.add(peer)
        async def dispose():
            self.peers.discard(peer)
            await peer.close()
        @peer.on("connectionstatechange")
        async def changed():
            if peer.connectionState in ("failed", "closed", "disconnected") and peer in self.peers:
                await dispose()
        async def expire():
            await asyncio.sleep(25)
            if peer in self.peers and peer.connectionState != "connected":
                await dispose()
        try:
            await peer.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
            track = Track()
            track.sender = peer.addTrack(track)
            if not hasattr(self, "gather_lock"):
                self.gather_lock = asyncio.Lock()
            async with self.gather_lock:
                original = aioice.ice.get_host_addresses
                aioice.ice.get_host_addresses = lambda *args, **kwargs: [address]
                try:
                    await peer.setLocalDescription(await peer.createAnswer())
                finally:
                    aioice.ice.get_host_addresses = original
            local_count = sum(line.startswith("a=candidate:") for line in peer.localDescription.sdp.splitlines())
            if not local_count:
                raise MobileRTCError("WebRTC: desktop could not bind a Tailscale UDP socket.")
            asyncio.create_task(expire())
            return {"type": peer.localDescription.type, "sdp": peer.localDescription.sdp,
                    "diagnostics": {"offered": offered, "accepted": accepted, "rewritten": rewritten, "desktop": local_count}}
        except BaseException:
            await dispose()
            raise

    def close(self):
        import asyncio
        async def shutdown():
            await asyncio.gather(*(p.close() for p in list(self.peers)), return_exceptions=True)
        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self.loop).result(timeout=5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


class MobileViewer:
    def __init__(self, login, icon, max_fps=30, prefer_nvenc=False):
        import json
        import hashlib
        import os
        import stat
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import urlsplit, unquote, parse_qs
        from io import BytesIO
        from PIL import Image
        from motion import camera_slug, recent_recordings, valid_camera_recording_folder

        self.max_fps = max_fps
        self.prefer_nvenc = prefer_nvenc
        self.login = login.strip().casefold()
        if not self.login:
            raise ValueError("Enter your Tailscale login.")
        self.lock = threading.Lock()
        self.catalog = []
        self.feeds = {}
        self.recording_folder = None
        self.clips = {}
        self.slots = threading.BoundedSemaphore(12)
        self.control_slots = threading.BoundedSemaphore(4)
        self.closed = threading.Event()
        self.video_slots = threading.BoundedSemaphore(6)
        self.rtc = None
        self.stun = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(5)

            def log_message(self, *args):
                pass

            def reply(self, status, content=b"", mime="text/plain; charset=utf-8"):
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; script-src 'self'; style-src 'self'; "
                                 "img-src 'self' blob: data:; connect-src 'self'; media-src 'self' blob:; "
                                 "manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'")
                self.end_headers()
                if content:
                    self.wfile.write(content)

            def authorized(self):
                # Serve strips spoofed identity headers before injecting its
                # authenticated identity. This backend must stay on loopback.
                logins = self.headers.get_all("Tailscale-User-Login") or []
                if (owner.closed.is_set() or len(logins) != 1
                        or logins[0].strip().casefold() != owner.login):
                    self.reply(403, b"Connect through Tailscale Serve with the authorized account.")
                    return False
                return True

            def do_GET(self):
                if not self.authorized():
                    return
                # Catalog/controls have their own capacity so video load cannot
                # starve the metadata requests that define the camera tiles.
                request_path = urlsplit(self.path).path
                slots = owner.control_slots if request_path.startswith("/api/") else owner.slots
                if not slots.acquire(blocking=False):
                    self.reply(503)
                    return
                try:
                    self.serve_request()
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    pass
                finally:
                    slots.release()

            def do_POST(self):
                if not self.authorized():
                    return
                request = urlsplit(self.path)
                if not request.path.startswith("/webrtc/"):
                    self.reply(404)
                    return
                # Browser offers must be same-origin and small.
                origin = self.headers.get("Origin", "")
                if origin != "https://" + self.headers.get("Host", ""):
                    self.reply(403, b"WebRTC: browser origin rejected.")
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 65536:
                        raise ValueError()
                    offer = json.loads(self.rfile.read(length))
                    if offer.get("type") != "offer" or not isinstance(offer.get("sdp"), str):
                        raise ValueError()
                except (ValueError, AttributeError, OSError):
                    self.reply(400)
                    return
                camera_id = unquote(request.path[len("/webrtc/"):])
                with owner.lock:
                    feed = owner.feeds.get(camera_id)
                    if feed is None:
                        self.reply(404)
                        return
                    if owner.rtc is None:
                        owner.rtc = MobileRTC(owner)
                    rtc = owner.rtc
                try:
                    options, fps = mobile_stream_options(parse_qs(request.query), min(owner.max_fps, feed.fps))
                    forwarded = ",".join(self.headers.get_all("X-Forwarded-For") or [])
                    answer = rtc.offer(camera_id, offer["sdp"], options, fps, forwarded)
                    self.reply(200, json.dumps(answer).encode(), "application/json")
                except MobileRTCError as exc:
                    self.reply(503, str(exc).encode())
                except ImportError:
                    self.reply(503, b"WebRTC: optional desktop support is missing.")
                except (TimeoutError, subprocess.TimeoutExpired):
                    self.reply(503, b"WebRTC: desktop negotiation timed out.")
                except Exception as exc:
                    self.reply(503, ("WebRTC: desktop setup failed (" + type(exc).__name__ + ").").encode())

            def serve_request(self):
                request = urlsplit(self.path)
                path = request.path
                static = {
                    "/": (MOBILE_HTML, "text/html; charset=utf-8"),
                    "/app.js": (MOBILE_JS, "application/javascript"),
                    "/app.css": (MOBILE_CSS, "text/css"),
                    "/sw.js": (MOBILE_SW, "application/javascript"),
                    "/manifest.webmanifest": (MOBILE_MANIFEST, "application/manifest+json"),
                }
                if path in static:
                    body, mime = static[path]
                    if path == "/":
                        body = body.replace('data-mobile-max="30"', f'data-mobile-max="{owner.max_fps}"')
                    self.reply(200, body.encode("utf-8"), mime)
                    return
                if path == "/icon.png":
                    self.reply(200, icon, "image/png")
                    return
                if path == "/api/webrtc-config":
                    import shutil
                    from pathlib import Path
                    executable = shutil.which("tailscale") or str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe")
                    forwarded = ",".join(self.headers.get_all("X-Forwarded-For") or [])
                    viewer = tailnet_viewer_address(forwarded, owner.login, executable)
                    if not viewer:
                        self.reply(403, b"Private STUN: viewer not verified.")
                        return
                    try:
                        result = subprocess.run([executable, "ip", "-4"], capture_output=True, text=True, timeout=5,
                                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        address = str(ipaddress.IPv4Address(result.stdout.strip()))
                        if ipaddress.ip_address(address) not in ipaddress.ip_network("100.64.0.0/10"):
                            raise ValueError()
                        with owner.lock:
                            if owner.closed.is_set():
                                raise OSError()
                            if owner.stun is None or owner.stun.address != address:
                                if owner.stun is not None:
                                    owner.stun.close()
                                owner.stun = PrivateMobileStun(address)
                            uri = owner.stun.allow(viewer)
                        self.reply(200, json.dumps({"iceServers": [{"urls": uri}]}).encode(), "application/json")
                    except (OSError, ValueError, subprocess.SubprocessError, MobileRTCError):
                        self.reply(503, b"Private STUN unavailable.")
                    return
                if path == "/api/cameras":
                    with owner.lock:
                        cameras = list(owner.catalog)
                        feeds = owner.feeds.copy()
                    result = []
                    for camera in cameras:
                        feed = feeds.get(camera["id"])
                        status, _, _, frame = feed.snapshot() if feed else ("Unavailable", "", 0, None)
                        result.append({**camera, "live": status == "Live" and frame is not None})
                    self.reply(200, json.dumps(result).encode(), "application/json")
                    return
                if path.startswith("/frame/"):
                    camera_id = unquote(path[len("/frame/"):])
                    with owner.lock:
                        feed = owner.feeds.get(camera_id)
                    if feed:
                        status, _, _, frame = feed.snapshot()
                        if status == "Live" and frame is not None:
                            image = Image.frombytes("RGB", feed.frame_size, frame)
                            options, _ = mobile_stream_options(parse_qs(request.query), owner.max_fps)
                            width, height, compression = options[:3]
                            image.thumbnail((width, height))
                            buffer = BytesIO()
                            image.save(buffer, format="JPEG", quality=compression)
                            self.reply(200, buffer.getvalue(), "image/jpeg")
                            return
                    self.reply(404)
                    return
                if path.startswith("/mjpeg/") or path.startswith("/h264/"):
                    method, camera_id = path.strip("/").split("/", 1)
                    with owner.lock:
                        feed = owner.feeds.get(unquote(camera_id))
                    if feed is None or feed.snapshot()[3] is None:
                        self.reply(404)
                        return
                    if not owner.video_slots.acquire(blocking=False):
                        self.reply(503)
                        return
                    try:
                        options, fps = mobile_stream_options(parse_qs(request.query), min(owner.max_fps, feed.fps))
                        if method == "mjpeg":
                            self.mjpeg(feed, options, fps)
                        else:
                            self.h264(feed, options, fps)
                    finally:
                        owner.video_slots.release()
                    return
                if path.startswith("/api/recordings/"):
                    self.list_clips(unquote(path[len("/api/recordings/"):]))
                    return
                if path.startswith("/clip/"):
                    self.play_clip(path[len("/clip/"):])
                    return
                self.reply(404)

            def stream_headers(self, mime, encoder=None):
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                if encoder:
                    self.send_header("X-Camera-Wall-Encoder", encoder)
                self.end_headers()

            def mjpeg(self, feed, options, fps):
                width, height, compression = options[:3]
                self.stream_headers("multipart/x-mixed-replace; boundary=frame")
                last = None
                next_frame = monotonic()
                while not owner.closed.is_set() and not feed.stop_event.is_set():
                    status, _, sequence, frame = feed.snapshot()
                    if status != "Live" or frame is None:
                        return
                    if sequence != last:
                        buffer = BytesIO()
                        mobile_image(feed, frame, (width, height)).save(buffer, "JPEG", quality=compression)
                        data = buffer.getvalue()
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                        self.wfile.flush()
                        last = sequence
                    next_frame = max(next_frame + 1 / fps, monotonic())
                    owner.closed.wait(max(0, next_frame - monotonic()))

            def h264(self, feed, options, fps):
                hardware = owner.prefer_nvenc and nvenc_available(feed.ffmpeg)
                for use_gpu in ([True, False] if hardware else [False]):
                    if self.h264_attempt(feed, options, fps, use_gpu):
                        return
                    if use_gpu:
                        nvenc_failed(feed.ffmpeg)
                self.reply(503, b"H.264 encoder could not start.")

            def h264_attempt(self, feed, options, fps, use_gpu):
                width, height, _ = options[:3]
                command = [feed.ffmpeg, "-hide_banner", "-loglevel", "error",
                           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
                           "-r", str(fps), "-i", "pipe:0", "-an",
                           *h264_encoder_args(use_gpu, options[3], fps, live=True),
                           *(["-maxrate", f"{options[5]}k", "-bufsize", f"{options[5]*2}k"] if options[5] else []),
                           "-movflags", "empty_moov+default_base_moof+frag_keyframe", "-f", "mp4", "pipe:1"]
                process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL,
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                done = threading.Event()

                def write_frames():
                    next_frame = monotonic()
                    try:
                        while not done.is_set() and not owner.closed.is_set() and not feed.stop_event.is_set():
                            status, _, _, frame = feed.snapshot()
                            if status != "Live" or frame is None:
                                break
                            image = mobile_image(feed, frame, (width, height))
                            if image.size != (width, height):
                                canvas = Image.new("RGB", (width, height))
                                canvas.paste(image, ((width-image.width)//2, (height-image.height)//2))
                                image = canvas
                            process.stdin.write(image.tobytes())
                            process.stdin.flush()
                            next_frame = max(next_frame + 1 / fps, monotonic())
                            done.wait(max(0, next_frame - monotonic()))
                    except OSError:
                        pass
                    finally:
                        try:
                            process.stdin.close()
                        except OSError:
                            pass

                writer = threading.Thread(target=write_frames, daemon=True)
                writer.start()
                try:
                    chunk = process.stdout.read1(16384)
                    if not chunk:
                        return False
                    self.stream_headers("video/mp4", "NVIDIA NVENC" if use_gpu else "Software")
                    while chunk and not owner.closed.is_set():
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        chunk = process.stdout.read1(16384)
                    if use_gpu and process.poll() not in (None, 0) and not feed.stop_event.is_set() and not owner.closed.is_set():
                        nvenc_failed(feed.ffmpeg)
                    return True
                finally:
                    done.set()
                    if process.poll() is None:
                        process.kill()
                    writer.join(2)
                    process.wait()
                    process.stdout.close()

            def list_clips(self, camera_id):
                with owner.lock:
                    folder = owner.recording_folder
                    cameras = list(owner.catalog)
                camera = next((entry for entry in cameras if entry["id"] == camera_id), None)
                if camera is None or folder is None:
                    self.reply(404)
                    return
                slug = camera_slug(camera["name"]).casefold()
                legacy = slug if sum(camera_slug(c["name"]).casefold() == slug for c in cameras) == 1 else None
                entries, paths = [], {}
                try:
                    for timestamp, clip in recent_recordings(folder, camera_id, legacy):
                        info = clip.lstat()
                        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        relative_path = clip.relative_to(folder).as_posix()
                        token = hashlib.sha256(f"{camera_id}\0{relative_path}".encode()).hexdigest()
                        paths[token] = (camera_id, clip)
                        entries.append({"id": token, "time": timestamp.isoformat(), "bytes": info.st_size})
                except OSError:
                    self.reply(503)
                    return
                with owner.lock:
                    if owner.recording_folder != folder:
                        self.reply(409)
                        return
                    owner.clips = {key: value for key, value in owner.clips.items() if value[0] != camera_id}
                    owner.clips.update(paths)
                self.reply(200, json.dumps(entries).encode(), "application/json")

            def play_clip(self, token):
                with owner.lock:
                    entry = owner.clips.get(token)
                    folder = owner.recording_folder
                    ids = {c["id"] for c in owner.catalog}
                if not entry or folder is None or entry[0] not in ids:
                    self.reply(404)
                    return
                camera_id, clip = entry
                try:
                    if clip.parent != folder and not valid_camera_recording_folder(folder, clip.parent, camera_id):
                        raise OSError()
                    info = clip.lstat()
                    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        raise OSError()
                    file = clip.open("rb")
                except OSError:
                    self.reply(404)
                    return
                with file:
                    opened = os.fstat(file.fileno())
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        self.reply(404)
                        return
                    size = opened.st_size
                    start, end = 0, size - 1
                    requested = self.headers.get("Range")
                    if requested:
                        match = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", requested)
                        if match and (match[1] or match[2]):
                            if match[1]:
                                start = int(match[1])
                                end = min(end, int(match[2])) if match[2] else end
                            else:
                                start = max(0, size - int(match[2]))
                        if not match or not (match[1] or match[2]) or start > end:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                    length = max(0, end - start + 1)
                    self.send_response(206 if requested else 200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    if requested:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    file.seek(start)
                    while length and not owner.closed.is_set():
                        chunk = file.read(min(length, 64 * 1024))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        length -= len(chunk)

        self.server = ThreadingHTTPServer(("127.0.0.1", MOBILE_PORT), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def publish(self, cameras, groups, feeds, recording_folder=None):
        # Explicit allowlist: do not serialize Camera objects, URLs or credentials.
        catalog = [{"id": c.id, "name": c.name,
                    "groups": [c.group_name] + [name for name, ids in groups.items() if c.id in ids]}
                   for c in cameras]
        with self.lock:
            if self.recording_folder != recording_folder:
                self.clips.clear()
            self.recording_folder = recording_folder
            self.catalog = catalog
            self.feeds = {c.id: feeds[c.id] for c in cameras if c.id in feeds}

    def close(self):
        self.closed.set()
        if self.stun is not None:
            self.stun.close()
        if self.rtc is not None:
            self.rtc.close()
        self.server.shutdown()
        self.server.server_close()


MOBILE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#101419">
<title>Camera Wall</title><link rel="icon" href="/icon.png">
<link rel="manifest" href="/manifest.webmanifest"><link rel="stylesheet" href="/app.css">
<script defer src="/app.js"></script></head>
<body data-mobile-max="30"><main><header><img src="/icon.png" alt=""><div><h1>Camera Wall <small class="mobile-version">v1.3.10</small></h1><p id="connection" role="status">Connecting…</p></div></header>
<div class="controls"><label>Streaming profile<select id="profile"><option value="manual">Manual</option><option value="wifi">Home Wi-Fi</option><option value="cellular">Cellular</option><option value="low">Low bandwidth</option></select></label><button id="save-profile" type="button">Save profile</button><label>Camera group<select id="group"><option>All</option></select></label>
<label class="check"><input type="checkbox" id="hide"> Hide offline</label>
<label>Resolution<select id="quality"><option value="low">320 × 180</option><option value="balanced" selected>640 × 360</option><option value="high">960 × 540</option><option value="full">1280 × 720</option></select></label>
<label id="jpeg-settings">JPEG quality<select id="jpeg"><option value="auto">Auto</option><option>45</option><option>65</option><option>78</option><option>85</option><option>95</option></select></label>
<label id="crf-settings" hidden>H.264 quality<select id="crf"><option value="auto">Auto</option><option value="30">Low · CRF 30</option><option value="26">Medium · CRF 26</option><option value="23">High · CRF 23</option><option value="20">Very high · CRF 20</option><option value="18">Best · CRF 18</option></select></label>
<label id="bitrate-settings" hidden>WebRTC initial bitrate<select id="bitrate"><option value="auto">Auto · adaptive</option><option value="300">300 kb/s</option><option value="600">600 kb/s</option><option value="1000">1 Mb/s</option><option value="1500">1.5 Mb/s</option><option value="2500">2.5 Mb/s</option></select></label>
<label>Stream method<select id="method"><option value="jpeg">JPEG polling</option><option value="mjpeg">MJPEG</option><option value="h264">H.264</option><option value="webrtc">WebRTC (experimental)</option></select></label>
<label>Frame rate<select id="fps"><option>1</option><option>2</option><option selected>5</option><option>8</option><option>10</option><option>15</option><option>20</option><option>30</option></select></label>
<label id="adaptive-settings" class="check" hidden><input type="checkbox" id="adaptive"> Adaptive H.264</label>
<label>Timeout<select id="timeout"><option value="5">5 s</option><option value="10" selected>10 s</option><option value="20">20 s</option><option value="30">30 s</option></select></label>
<label>Retry delay<select id="retry"><option value="1">1 s</option><option value="2" selected>2 s</option><option value="5">5 s</option><option value="8">8 s</option></select></label>
<label class="check"><input type="checkbox" id="cycle"> Cycle</label>
<label id="cycle-settings" hidden>Seconds<input id="seconds" type="number" min="1" max="3600" value="10"></label>
<button id="recordings">Recordings</button></div>
<p id="fps-note" role="status"></p><div id="focus-tools" hidden><button id="back" type="button">Back to grid</button><button id="focus-settings" type="button" aria-expanded="false">Settings</button></div><section id="grid" aria-label="Camera feeds"></section>
<p id="empty" hidden>No cameras in this view.</p>
<section id="clips" hidden><button id="close-clips">Back to live</button><h2>Recordings</h2>
<label>Camera<select id="clip-camera"></select></label><p id="clip-status" role="status"></p>
<video id="player" controls playsinline preload="metadata" hidden></video><div id="clip-list"></div></section></main></body></html>"""

MOBILE_CSS = """*{box-sizing:border-box}body{margin:0;background:#101419;color:#edf2f7;font:15px system-ui,sans-serif}
main{max-width:1100px;margin:auto;padding:16px}header{display:flex;align-items:center;gap:12px;margin-bottom:20px}
.mobile-version{font-size:12px;color:#a6b4c5}header img{width:50px;height:50px}h1{margin:0;font-size:24px}p{margin:4px 0;color:#a6b4c5}
.controls{display:flex;align-items:end;gap:12px;flex-wrap:wrap;margin-bottom:16px}
label{display:grid;gap:6px;color:#a6b4c5}.check{display:flex;align-items:center;min-height:42px}
select,button,input[type=number]{font:inherit;background:#1b222b;color:#edf2f7;border:1px solid #303a47;border-radius:8px;padding:10px}
select{min-width:130px;max-width:200px}#grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
#grid.focus{grid-template-columns:1fr}.tile{display:block;padding:0;overflow:hidden;text-align:left;cursor:pointer}
.tile header{margin:0;padding:9px;display:flex;align-items:center;justify-content:space-between;gap:5px}
.tile strong{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.status{color:#79dbb0;font-size:12px}
.tile.offline .status{color:#f4c378}.preview{aspect-ratio:16/9;background:#090d12;display:grid;place-items:center}
.preview img,.preview video{width:100%;height:100%;object-fit:contain;grid-area:1/1}.preview span{grid-area:1/1;color:#a6b4c5}
#back{margin-bottom:10px}#seconds{width:85px}#clips video{width:100%;max-height:55vh;margin:12px 0;background:#090d12}#clip-list{display:grid;gap:8px;margin-top:12px}#clip-list button{text-align:left}.bitrate{font-size:11px;color:#a6b4c5;white-space:normal;overflow-wrap:anywhere;min-height:16px;padding:2px 5px}[hidden]{display:none!important}@media(min-width:750px){#grid{grid-template-columns:repeat(3,minmax(0,1fr))}#grid.focus{grid-template-columns:1fr}}
#focus-tools{display:flex;align-items:center;justify-content:space-between;gap:8px}#focus-tools button{margin:0}
main.focus-view{position:fixed;inset:0;max-width:none;width:100%;height:100vh;height:100dvh;margin:0;padding:max(8px,env(safe-area-inset-top)) max(8px,env(safe-area-inset-right)) max(8px,env(safe-area-inset-bottom)) max(8px,env(safe-area-inset-left));display:flex;flex-direction:column;gap:8px;overflow:hidden}
main.focus-view>header,main.focus-view>#fps-note{display:none}
main.focus-view>.controls{display:none}
main.focus-view.show-controls>.controls{display:flex;position:absolute;z-index:5;top:52px;left:8px;right:8px;max-height:calc(100% - 60px);overflow:auto;background:#101419;border:1px solid #303a47;border-radius:10px;padding:12px;margin:0}
main.focus-view>#grid{flex:1;min-height:0;min-width:0;grid-template-rows:minmax(0,1fr);grid-template-columns:minmax(0,1fr)}
main.focus-view .tile{display:grid;grid-template-rows:auto minmax(0,1fr) auto;height:100%;min-height:0;min-width:0}
main.focus-view .preview{aspect-ratio:auto;min-height:0;min-width:0;overflow:hidden}
main.focus-view .preview img,main.focus-view .preview video{max-width:100%;max-height:100%;min-width:0;min-height:0;object-fit:contain}
@media(orientation:landscape) and (max-height:500px){main:not(.focus-view){padding:8px}main:not(.focus-view)>header{margin-bottom:8px}main:not(.focus-view) .controls{gap:6px;margin-bottom:8px}.tile header{padding:5px 8px}}
"""

MOBILE_MANIFEST = """{"name":"Camera Wall","short_name":"Camera Wall","id":"/","start_url":"/","scope":"/","display":"standalone","background_color":"#101419","theme_color":"#101419","icons":[{"src":"/icon.png","sizes":"512x512","type":"image/png","purpose":"any"}]}"""

MOBILE_SW = """const CACHE='camera-wall-ui-1.3.10';
self.addEventListener('install',event=>event.waitUntil(self.skipWaiting()));
self.addEventListener('activate',event=>event.waitUntil((async()=>{
 for(const k of await caches.keys())if(k.startsWith('camera-wall-ui-'))await caches.delete(k);
 await self.clients.claim();
})()));
self.addEventListener('fetch',event=>{
 const url=new URL(event.request.url);
 if(event.request.method!=='GET'||url.origin!==self.location.origin)return;
 if(event.request.mode==='navigate')event.respondWith(fetch(event.request,{cache:'no-store'}).catch(()=>new Response(
  '<!doctype html><meta name="viewport" content="width=device-width"><title>Camera Wall offline</title><h1>Camera Wall offline</h1><p>Check Tailscale, then refresh this page.</p>',
  {status:503,headers:{'Content-Type':'text/html; charset=utf-8','Cache-Control':'no-store'}})));
});"""

MOBILE_JS = """const grid=document.querySelector('#grid'), group=document.querySelector('#group'), hide=document.querySelector('#hide'),
 connection=document.querySelector('#connection'), empty=document.querySelector('#empty'), back=document.querySelector('#back'),
 quality=document.querySelector('#quality'), cycle=document.querySelector('#cycle'), seconds=document.querySelector('#seconds'),
 clips=document.querySelector('#clips'), clipCamera=document.querySelector('#clip-camera'), player=document.querySelector('#player');
const method=document.querySelector('#method'), fps=document.querySelector('#fps'), jpeg=document.querySelector('#jpeg'), crf=document.querySelector('#crf'), bitrate=document.querySelector('#bitrate');
const profile=document.querySelector('#profile'), timeout=document.querySelector('#timeout'), retry=document.querySelector('#retry'), adaptive=document.querySelector('#adaptive'), focusTools=document.querySelector('#focus-tools'), focusSettings=document.querySelector('#focus-settings'), main=document.querySelector('main');
const videoSettings=[quality,method,fps,jpeg,crf,bitrate,timeout,retry,adaptive];
const presetProfiles={wifi:{quality:'high',method:'h264',fps:'15',crf:'23',timeout:'10',retry:'2',adaptive:false},cellular:{quality:'balanced',method:'h264',fps:'5',crf:'26',timeout:'20',retry:'2',adaptive:true},low:{quality:'low',method:'h264',fps:'2',crf:'30',timeout:'30',retry:'5',adaptive:true}};
const adaptiveCaps=[150,250,400,600,900,1200,1800,2500];
const liveStats=new Map();
function statsFor(id){if(!liveStats.has(id))liveStats.set(id,{reconnects:0,capIndex:null});return liveStats.get(id)}
function initialCap(){const q={low:1,balanced:3,high:5,full:6}[quality.value]??3;return Math.min(7,Math.max(0,q+(Number(fps.value)>10?1:Number(fps.value)<=2?-1:0)))}
function activeCap(node){if(method.value!=='h264'||!adaptive.checked||!node)return 0;const s=node.metrics;if(s.capIndex===null)s.capIndex=initialCap();return adaptiveCaps[s.capIndex]}
function timeoutMs(){return Math.max(5000,Number(timeout.value)*1000)}
function retryMs(){return Math.max(1000,Number(retry.value)*1000)}
function settingValue(el){return el.type==='checkbox'?el.checked:el.value}
function setSetting(el,v){if(el.type==='checkbox')el.checked=v===true||v==='true';else if([...el.options].some(o=>o.value===String(v)))el.value=String(v)}
function storedProfile(name){try{return JSON.parse(localStorage.getItem('camera-wall-profile-'+name)||'null')}catch{return null}}
function saveSettings(){try{for(const el of videoSettings)localStorage.setItem('camera-wall-'+el.id,String(settingValue(el)));localStorage.setItem('camera-wall-profile',profile.value);localStorage.setItem('camera-wall-hide-offline',String(hide.checked))}catch{}}
function resetStreams(){for(const node of current.values())removeTile(node);current.clear();for(const s of liveStats.values())s.capIndex=null;render()}

function modeControls(){document.querySelector('#jpeg-settings').hidden=!['jpeg','mjpeg'].includes(method.value);document.querySelector('#crf-settings').hidden=method.value!=='h264';document.querySelector('#bitrate-settings').hidden=method.value!=='webrtc';document.querySelector('#adaptive-settings').hidden=method.value!=='h264'}
function streamArgs(node){return '?'+new URLSearchParams({quality:quality.value,fps:fps.value,jpeg:jpeg.value,crf:crf.value,bitrate:bitrate.value,cap:String(activeCap(node))})}

let cameras=[],focused='',current=new Map(),cycleId='',cycleAt=0,clipRequest=0;
let preferredGroup='All';
try{preferredGroup=localStorage.getItem('camera-wall-group')||'All'}catch{}
function rememberGroup(value){preferredGroup=value;try{localStorage.setItem('camera-wall-group',value)}catch{}}

const lastLive=new Map();
const OFFLINE_GRACE=6000;
function temporarilyOffline(c){return !c.live && performance.now()-(lastLive.get(c.id)??-Infinity)<OFFLINE_GRACE}
let stunConfigPromise=null, stunConfigAt=0;
function firefoxStunConfig(){if(!stunConfigPromise||performance.now()-stunConfigAt>40000){stunConfigAt=performance.now();stunConfigPromise=fetch('/api/webrtc-config',{cache:'no-store',signal:AbortSignal.timeout(10000)}).then(r=>r.ok?r.json():{}).catch(()=>({}))}return stunConfigPromise}
try{for(const el of videoSettings){const v=localStorage.getItem('camera-wall-'+el.id);if(v!==null)setSetting(el,v)}if(!localStorage.getItem('camera-wall-fps'))fps.value=({low:'2',balanced:'5',high:'8'})[quality.value]||'5';hide.checked=localStorage.getItem('camera-wall-hide-offline')==='true';setSetting(profile,localStorage.getItem('camera-wall-profile')||'manual')}catch{}
const maxFps=Number(document.body.dataset.mobileMax)||30;
for(const option of fps.options)option.disabled=Number(option.value)>maxFps;
if(Number(fps.value)>maxFps)fps.value=String(maxFps);
document.querySelector('#fps-note').textContent='Desktop mobile limit: '+maxFps+' FPS · camera source may be slower.';
modeControls();
function interval(){return Math.min(3600,Math.max(1,Number(seconds.value)||10))*1000}
function stopTransport(node){if(node.abort)node.abort.abort();if(node.peer)node.peer.close();if(node.mediaUrl)URL.revokeObjectURL(node.mediaUrl);if(node.imageUrl)URL.revokeObjectURL(node.imageUrl);const v=node.querySelector('video');v.pause();v.srcObject=null;v.removeAttribute('src');v.load();v.hidden=true;node.querySelector('img').hidden=true;node.abort=null;node.peer=null;node.mediaUrl=null;node.imageUrl=null;node.lastProgress=0;node.encoder='';node.querySelector('.bitrate').textContent=''}
function removeTile(node){stopTransport(node);node.remove()}
function render(){
 const names=['All',...new Set(cameras.flatMap(c=>c.groups))].filter((n,i,a)=>a.indexOf(n)===i);
 if(JSON.stringify(names)!==JSON.stringify(Array.from(group.options,o=>o.value))){
  group.replaceChildren(...names.map(n=>new Option(n,n)));
 }
 // The first render may run before the camera catalog arrives. Preserve the
 // saved group until a populated catalog can validate it.
 if(names.includes(preferredGroup))group.value=preferredGroup;
 else{group.value='All';if(cameras.length)rememberGroup('All')}
 let visible=cameras.filter(c=>(group.value==='All'||c.groups.includes(group.value))&&(!hide.checked||c.live||temporarilyOffline(c)));
 if(focused&&!visible.some(c=>c.id===focused))focused='';
 if(cycle.checked&&visible.length&&!focused){
  const index=visible.findIndex(c=>c.id===cycleId);
  if(index<0||performance.now()>=cycleAt){cycleId=visible[(index+1)%visible.length].id;cycleAt=performance.now()+interval()}
  visible=visible.filter(c=>c.id===cycleId);
 }
 if(focused)visible=visible.filter(c=>c.id===focused);
 if(!clips.hidden)visible=[];
 const single=(!!focused||cycle.checked)&&clips.hidden;
 grid.classList.toggle('focus',single);main.classList.toggle('focus-view',single);focusTools.hidden=!single;
 if(!single){main.classList.remove('show-controls');focusSettings.setAttribute('aria-expanded','false')}
 empty.hidden=visible.length!==0||!clips.hidden;
 const ids=new Set(visible.map(c=>c.id));
 for(const [id,node] of current){if(!ids.has(id)){removeTile(node);current.delete(id)}}
 for(const c of visible){
  let node=current.get(c.id);
  if(!node){
   node=document.createElement('button');node.className='tile';node.metrics=statsFor(c.id);node.rxBytes=0;node.rxFrames=0;node.measuredAt=performance.now();node.previousVideoFrames=0;node.lastProgress=0;node.innerHTML='<header><strong></strong><span class="status"></span></header><div class="preview"><span>Waiting for video</span><img alt="" hidden><video autoplay muted playsinline hidden></video></div><div class="bitrate"></div>';
   node.addEventListener('click',()=>{focused=focused===c.id?'':c.id;cycleAt=performance.now()+interval();render()});
   current.set(c.id,node);grid.append(node);
  }
  node.querySelector('strong').textContent=c.name;node.querySelector('.status').textContent=c.live?'Live':temporarilyOffline(c)?'Reconnecting':'Offline';
  node.classList.toggle('offline',!c.live);node.live=c.live;
  if(!c.live){if(node.abort||node.imageUrl)stopTransport(node);node.querySelector('.preview span').textContent=temporarilyOffline(c)?'Reconnecting to camera…':'Waiting for video'}
 }
}
group.addEventListener('change',()=>{rememberGroup(group.value);focused='';cycleId='';render()});
hide.addEventListener('change',()=>{saveSettings();render()});back.addEventListener('click',()=>{focused='';if(cycle.checked){cycle.checked=false;cycleId='';document.querySelector('#cycle-settings').hidden=true}render()});
focusSettings.addEventListener('click',()=>{const open=main.classList.toggle('show-controls');focusSettings.setAttribute('aria-expanded',String(open))});
cycle.addEventListener('change',()=>{focused='';cycleId='';document.querySelector('#cycle-settings').hidden=!cycle.checked;render()});
seconds.addEventListener('change',()=>{seconds.value=interval()/1000;cycleAt=performance.now()+interval()});
for(const el of videoSettings)el.addEventListener('change',()=>{modeControls();saveSettings();resetStreams()});
profile.addEventListener('change',()=>{const values=storedProfile(profile.value)||presetProfiles[profile.value];if(values)for(const el of videoSettings)if(el.id in values)setSetting(el,values[el.id]);if(Number(fps.value)>maxFps)fps.value=String(maxFps);modeControls();saveSettings();resetStreams()});
document.querySelector('#save-profile').addEventListener('click',()=>{const button=document.querySelector('#save-profile');try{localStorage.setItem('camera-wall-profile-'+profile.value,JSON.stringify(Object.fromEntries(videoSettings.map(el=>[el.id,settingValue(el)]))));saveSettings();button.textContent='Saved';setTimeout(()=>button.textContent='Save profile',1500)}catch{button.textContent='Could not save';setTimeout(()=>button.textContent='Save profile',1500)}});
document.addEventListener('visibilitychange',()=>{if(document.hidden){for(const node of current.values())stopTransport(node)}else render()});
async function poll(){
 if(!document.hidden){
  try{
   const response=await fetch('/api/cameras',{cache:'no-store',signal:AbortSignal.timeout(timeoutMs())});
   if(response.status===401||response.status===403){cameras=[];lastLive.clear();render();connection.textContent='Access denied';setTimeout(poll,1000);return}
   if(!response.ok)throw Error('Unavailable');
   const next=await response.json();if(!Array.isArray(next))throw Error('Invalid catalog');
   // A successful catalog is authoritative; transient request failures are not.
   const ids=new Set(next.map(c=>c.id));for(const id of lastLive.keys())if(!ids.has(id))lastLive.delete(id);
   for(const c of next)if(c.live)lastLive.set(c.id,performance.now());
   cameras=next;connection.textContent='Connected · live preview';render();
  }catch{connection.textContent='Connection interrupted · retrying…'}
 }
 setTimeout(poll,1000);
}
async function frame(id,node){
 if(node.busy||!node.live||performance.now()<(node.retryAt||0))return;
 node.busy=true;const started=performance.now();
 try{
  const response=await fetch('/frame/'+encodeURIComponent(id) +streamArgs(),{cache:'no-store',signal:AbortSignal.timeout(timeoutMs())});
  if(!response.ok)throw Error();
  const blob=await response.blob();
  if(current.get(id)!==node||!node.live)return;
  const image=node.querySelector('img'), next=URL.createObjectURL(blob), old=node.imageUrl;
  node.imageUrl=next;image.src=next;image.hidden=false;if(old)URL.revokeObjectURL(old);
  const now=performance.now(), elapsed=Math.max(now-(node.lastFrame||started),(1000/Number(fps.value)));
  const kbps=blob.size*8/elapsed;
  node.kbps=node.kbps===undefined?kbps:node.kbps*.7+kbps*.3;node.lastFrame=now;
  node.rxBytes+=blob.size;node.rxFrames++;node.lastProgress=now;node.hadFailure=false;
 }catch{if(current.get(id)===node){node.querySelector('img').hidden=true;if(!node.hadFailure){node.metrics.reconnects++;node.hadFailure=true}node.retryAt=performance.now()+retryMs();node.querySelector('.preview span').textContent='Reconnecting…'}}
 finally{node.busy=false}
}
function measureStreams(){
 const now=performance.now();
 for(const node of current.values()){
  const elapsed=Math.max(1,now-node.measuredAt), video=node.querySelector('video');
  if(!video.hidden&&video.getVideoPlaybackQuality){const total=video.getVideoPlaybackQuality().totalVideoFrames;node.rxFrames=Math.max(0,total-node.previousVideoFrames);node.previousVideoFrames=total}
  const rate=node.rxBytes*8/elapsed, actual=node.rxFrames*1000/elapsed;
  const receiving=node.lastProgress&&now-node.lastProgress<timeoutMs();
  const cap=activeCap(node);
  node.querySelector('.bitrate').textContent=(node.live?(receiving?'Receiving':'Waiting'):'Offline')+' · '+actual.toFixed(1)+' FPS · '+(rate>=1000?(rate/1000).toFixed(1)+' Mb/s':Math.round(rate)+' kb/s')+' · '+node.metrics.reconnects+' retries'+(cap?' · cap '+cap+' kb/s':'')+(node.encoder?' · '+node.encoder:'');
  node.rxBytes=0;node.rxFrames=0;node.measuredAt=now;
 }
}
function showImage(node,blob){const image=node.querySelector('img'),next=URL.createObjectURL(blob),old=node.imageUrl;node.imageUrl=next;image.src=next;image.hidden=false;node.rxFrames++;node.lastProgress=performance.now();if(old)URL.revokeObjectURL(old)}
async function transport(id,node){
 const controller=new AbortController();node.previousVideoFrames=0;node.lastProgress=0;node.encoder='';node.abort=controller;const signal=controller.signal,mode=method.value;
 const args=streamArgs(node), path='/'+mode+'/'+encodeURIComponent(id)+args;
 const status=node.querySelector('.preview span'),video=node.querySelector('video');
 status.textContent='Connecting '+mode.toUpperCase()+'…';
 let timer=null,timedOut=false;
 function touch(){clearTimeout(timer);if(mode!=='webrtc')timer=setTimeout(()=>{timedOut=true;controller.abort()},timeoutMs())}
 function count(n){node.rxBytes+=n;if(n>0){node.lastProgress=performance.now();touch()}}
 touch();
 try{
  if(mode==='mjpeg'){
   const r=await fetch(path,{signal,cache:'no-store'});if(!r.ok)throw Error('MJPEG unavailable');
   const reader=r.body.getReader();let buffer=new Uint8Array(0),length=null;
   while(!signal.aborted){
    const {done,value}=await reader.read();if(done)throw Error('Stream ended');count(value.length);
    const next=new Uint8Array(buffer.length+value.length);next.set(buffer);next.set(value,buffer.length);buffer=next;
    while(buffer.length){
     if(length===null){
      let end=-1;for(let i=0;i+3<buffer.length;i++)if(buffer[i]===13&&buffer[i+1]===10&&buffer[i+2]===13&&buffer[i+3]===10){end=i;break}
      if(end<0){if(buffer.length>4096)throw Error('Invalid MJPEG header');break}
      const match=new TextDecoder().decode(buffer.slice(0,end)).match(/Content-Length: (\\d+)/i);
      if(!match||Number(match[1])>5000000)throw Error('Invalid MJPEG frame');
      length=Number(match[1]);buffer=buffer.slice(end+4);
     }
     if(buffer.length<length)break;
     showImage(node,new Blob([buffer.slice(0,length)],{type:'image/jpeg'}));buffer=buffer.slice(length);length=null;
    }
   }
  }else if(mode==='h264'){
   const codec='video/mp4; codecs="avc1.42C01F"';
   if(!window.MediaSource||!MediaSource.isTypeSupported(codec))throw Error('H.264 not supported by this browser');
   const source=new MediaSource();node.mediaUrl=URL.createObjectURL(source);video.src=node.mediaUrl;
   await new Promise((resolve,reject)=>{source.addEventListener('sourceopen',resolve,{once:true});signal.addEventListener('abort',()=>reject(Error('Stopped')),{once:true})});
   const sb=source.addSourceBuffer(codec);
   const update=(action)=>new Promise((resolve,reject)=>{const clean=()=>{sb.removeEventListener('updateend',done);sb.removeEventListener('error',fail);signal.removeEventListener('abort',fail)};const done=()=>{clean();resolve()};const fail=()=>{clean();reject(Error('Video buffer stopped'))};sb.addEventListener('updateend',done);sb.addEventListener('error',fail);signal.addEventListener('abort',fail,{once:true});try{action()}catch(e){clean();reject(e)}});
   const r=await fetch(path,{signal,cache:'no-store'});if(!r.ok)throw Error('H.264 unavailable');
   node.encoder=r.headers.get('X-Camera-Wall-Encoder')||'';
   const reader=r.body.getReader();while(!signal.aborted){
    const {done,value}=await reader.read();if(done)throw Error('Stream ended');count(value.length);
    await update(()=>sb.appendBuffer(value));
    if(sb.buffered.length){const end=sb.buffered.end(sb.buffered.length-1);if(end-video.currentTime>4)video.currentTime=Math.max(0,end-1);if(video.currentTime-sb.buffered.start(0)>8)await update(()=>sb.remove(sb.buffered.start(0),video.currentTime-4));video.hidden=false;video.play().catch(()=>{})}
   }
  }else{
   if(!window.RTCPeerConnection)throw Error('WebRTC not supported by this browser');
   let iceServers=[], privateStun=false;
   if(navigator.userAgent.includes('Firefox/')){
    const config=await firefoxStunConfig();iceServers=config.iceServers||[];privateStun=iceServers.length>0;
   }
   if(signal.aborted)return;
   const peer=new RTCPeerConnection({iceServers});node.peer=peer;
   peer.addTransceiver('video',{direction:'recvonly'});
   peer.ontrack=e=>{video.srcObject=e.streams[0]||new MediaStream([e.track]);video.hidden=false;video.play().catch(()=>{})};
   await peer.setLocalDescription(await peer.createOffer());
   await new Promise(resolve=>{if(peer.iceGatheringState==='complete')resolve();else{const t=setTimeout(resolve,privateStun?8000:5000);peer.addEventListener('icegatheringstatechange',()=>{if(peer.iceGatheringState==='complete'){clearTimeout(t);resolve()}})}});
   if(signal.aborted)return;
   const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(peer.localDescription),signal});
   if(!r.ok)throw Error('WebRTC HTTP '+r.status+': '+(await r.text()).slice(0,160));
   const answer=await r.json(), d=answer.diagnostics||{};
   const counts=' · ICE '+(d.accepted??'?')+'/'+(d.offered??'?')+' viewer, '+(d.desktop??'?')+' PC · '+(d.rewritten??0)+' mapped'+(privateStun?' · private STUN':'');
   await peer.setRemoteDescription({type:answer.type,sdp:answer.sdp});
   let old=0,connectedAt=performance.now();
   while(!signal.aborted){
    await new Promise(resolve=>setTimeout(resolve,1000));
    if(['failed','closed','disconnected'].includes(peer.connectionState)||(peer.connectionState!=='connected'&&performance.now()-connectedAt>Math.max(25000,timeoutMs())))throw Error('WebRTC '+peer.connectionState+' / ICE '+peer.iceConnectionState+counts);
    if(peer.connectionState!=='connected')status.textContent='WebRTC '+peer.iceConnectionState+counts;else status.textContent='Waiting for video';
    let total=0;for(const item of (await peer.getStats()).values())if(item.type==='inbound-rtp'&&item.kind==='video')total+=item.bytesReceived||0;
    count(Math.max(0,total-old));old=total;
   }
  }
 }catch(e){if(node.abort===controller&&(!signal.aborted||timedOut)){
   node.metrics.reconnects++;
   if(mode==='h264'&&adaptive.checked&&node.metrics.capIndex!==null)node.metrics.capIndex=Math.max(0,node.metrics.capIndex-1);
   stopTransport(node);node.retryAt=performance.now()+retryMs();status.textContent=timedOut?'Stream stalled · reconnecting…':(e.message||'Stream unavailable');
  }}finally{clearTimeout(timer)}
}
function frames(){
 if(!document.hidden&&clips.hidden){if(cycle.checked)render();for(const [id,node] of current){if(method.value==='jpeg')frame(id,node);else if(node.live&&!node.abort&&performance.now()>(node.retryAt||0))transport(id,node)}}
 setTimeout(frames,(1000/Number(fps.value))||200)
}
function stopVideo(){player.pause();player.removeAttribute('src');player.load();player.hidden=true}
async function listClips(){
 const request=++clipRequest;stopVideo();const list=document.querySelector('#clip-list'),status=document.querySelector('#clip-status');
 list.replaceChildren();status.textContent='Loading recordings…';
 if(!clipCamera.value){status.textContent='No camera selected.';return}
 try{
  const response=await fetch('/api/recordings/'+encodeURIComponent(clipCamera.value),{cache:'no-store',signal:AbortSignal.timeout(6000)});
  if(!response.ok)throw Error();const entries=await response.json();if(request!==clipRequest||clips.hidden)return;
  status.textContent=entries.length?'':'No recordings found.';
  for(const entry of entries){const button=document.createElement('button');button.textContent=new Date(entry.time).toLocaleString()+' · '+(entry.bytes/1048576).toFixed(1)+' MB';button.onclick=()=>{player.src='/clip/'+entry.id;player.hidden=false;player.play().catch(()=>{})};list.append(button)}
 }catch{if(request===clipRequest)status.textContent='Could not load recordings.'}
}
document.querySelector('#recordings').onclick=()=>{const prior=focused;clips.hidden=false;grid.hidden=true;clipCamera.replaceChildren(...cameras.map(c=>new Option(c.name,c.id)));if(prior)clipCamera.value=prior;render();listClips()};
document.querySelector('#close-clips').onclick=()=>{++clipRequest;stopVideo();clips.hidden=true;grid.hidden=false;render()};
clipCamera.onchange=listClips;
if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js',{updateViaCache:'none'}).then(r=>r.update()).catch(()=>{});
poll();frames();setInterval(measureStreams,1000);"""


def ensure_tailscale_serve(cancelled):
    """Start the installed, signed-in client and its private Camera Wall endpoint."""
    import json
    import os
    import shutil
    from pathlib import Path

    executable = shutil.which("tailscale")
    if not executable and os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        if candidate.is_file():
            executable = str(candidate)
    if not executable:
        return "Tailscale was not found. Install and sign in to Tailscale first."

    def command(*args):
        return subprocess.run([executable, *args], capture_output=True, text=True, timeout=25,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    try:
        status = command("status", "--json")
        state = json.loads(status.stdout).get("BackendState")
        if state == "Stopped" and not cancelled.is_set():
            result = command("up", "--timeout=15s")
            if result.returncode:
                return "Tailscale could not connect. Open Tailscale and sign in."
            status = command("status", "--json")
            state = json.loads(status.stdout).get("BackendState")
        if state != "Running":
            return "Tailscale is not connected. Open Tailscale and sign in."
        if cancelled.is_set():
            return ""
        config = command("serve", "status", "--json")
        if config.returncode:
            return "Could not read Tailscale Serve settings."
        data = json.loads(config.stdout or "{}") or {}
        expected = f"http://127.0.0.1:{MOBILE_PORT}"
        for host, enabled in (data.get("AllowFunnel") or {}).items():
            if host.endswith(":8443") and enabled:
                return "Tailscale port 8443 has public Funnel enabled. Disable Funnel on that port first."
        for host, web in (data.get("Web") or {}).items():
            if host.endswith(":8443"):
                handlers = web.get("Handlers") or {}
                if handlers.get("/", {}).get("Proxy", "").rstrip("/") == expected and len(handlers) == 1:
                    return "Tailscale private mobile access is ready."
                return "Tailscale port 8443 is already used by another service."
        if "8443" in (data.get("TCP") or {}):
            return "Tailscale port 8443 is already used by another service."
        if cancelled.is_set():
            return ""
        result = command("serve", "--bg", "--https=8443", expected)
        if result.returncode:
            return "Tailscale Serve could not start. Check HTTPS and Serve settings."
        return "Tailscale private mobile access is ready."
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return "Unable to start Tailscale automatically. Check the Tailscale app."
