"""Local, video-only WebRTC diagnostic for a Creality printer."""

import base64
import binascii
import http.client
import ipaddress
import json
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 131072
PAGE = r"""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>K1 Max camera test</title>
<style>
* { box-sizing: border-box }
body { margin: 0; background: #101419; color: #edf2f7; font: 16px system-ui, sans-serif }
main { max-width: 900px; margin: 3rem auto; padding: 0 20px }
h1 { margin-bottom: .6rem }
form { display: flex; align-items: flex-end; flex-wrap: wrap; gap: .65rem }
label { display: grid; gap: .35rem }
input, button { font: inherit; border-radius: 6px; border: 1px solid #526072; padding: .65rem }
input { background: #1b222b; color: inherit }
button { color: #17102c; background: #b9aafa; cursor: pointer }
button:disabled { opacity: .55 }
p { min-height: 3em; color: #c6d1e0; overflow-wrap: anywhere }
video { display: block; width: 100%; max-height: 65vh; aspect-ratio: 16 / 9; background: #090d12 }
</style>
<main>
<h1>K1 Max camera test</h1>
<form id="form">
<label>Printer IP address <input id="address" placeholder="192.168.1.50" required></label>
<button id="start">Test camera</button>
<button id="stop" type="button" disabled>Stop</button>
</form>
<p id="status" role="status">Enter the same printer IP you used in Camera Wall.</p>
<video id="video" autoplay muted playsinline></video>
</main>
<script>
const form = document.querySelector("#form");
const address = document.querySelector("#address");
const start = document.querySelector("#start");
const stop = document.querySelector("#stop");
const status = document.querySelector("#status");
const video = document.querySelector("#video");
let active;

function finish(session, message) {
  if (active !== session) return;
  active = null;
  clearTimeout(session.timer);
  session.request.abort();
  session.peer.close();
  video.srcObject = null;
  start.disabled = false;
  stop.disabled = true;
  status.textContent = message;
}

function gather(peer) {
  if (peer.iceGatheringState === "complete") return Promise.resolve();
  return new Promise(resolve => {
    const done = () => {
      clearTimeout(timer);
      peer.removeEventListener("icegatheringstatechange", changed);
      resolve();
    };
    const changed = () => {
      if (peer.iceGatheringState === "complete") done();
    };
    const timer = setTimeout(done, 3500);
    peer.addEventListener("icegatheringstatechange", changed);
  });
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (active) return;
  if (typeof RTCPeerConnection !== "function") {
    status.textContent = "Open this page in a browser that supports WebRTC.";
    return;
  }
  const peer = new RTCPeerConnection({iceServers: []});
  const session = {peer, request: new AbortController(), answered: false, playing: false};
  active = session;
  start.disabled = true;
  stop.disabled = false;
  status.textContent = "Preparing the browser’s WebRTC offer…";
  video.onplaying = () => {
    if (active !== session || !video.videoWidth) return;
    session.playing = true;
    clearTimeout(session.timer);
    status.textContent = `Video playing directly at ${video.videoWidth} × ${video.videoHeight}.`;
  };
  peer.ontrack = event => {
    if (active === session) video.srcObject = new MediaStream([event.track]);
  };
  peer.onconnectionstatechange = () => {
    if (active !== session) return;
    if (peer.connectionState === "failed") {
      finish(session, session.playing ? "The direct video connection dropped." :
        "The printer answered, but the browser could not establish the WebRTC media connection.");
    } else if (session.answered && !session.playing && peer.connectionState === "connected") {
      status.textContent = "WebRTC connected. Waiting for the printer to send video…";
    }
  };
  session.timer = setTimeout(() => {
    const message = !session.answered ? "No usable WebRTC answer arrived in time." :
      `The printer answered, but no video played. Browser connection: ${peer.connectionState}.`;
    finish(session, message);
  }, 24000);
  try {
    peer.addTransceiver("video", {direction: "recvonly"});
    await peer.setLocalDescription(await peer.createOffer());
    await gather(peer);
    if (active !== session) return;
    status.textContent = "Sending the WebRTC offer to the printer on port 8000…";
    const response = await fetch("/offer", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({address: address.value.trim(), sdp: peer.localDescription.sdp}),
      signal: session.request.signal,
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    if (active !== session) return;
    session.answered = true;
    status.textContent = "The printer returned a WebRTC answer. Waiting for video…";
    await peer.setRemoteDescription({type: "answer", sdp: data.sdp});
  } catch (error) {
    finish(session, error.message || "The WebRTC test failed.");
  }
});

stop.addEventListener("click", () => {
  if (active) finish(active, "Test stopped.");
});
</script>
</html>""".encode("utf-8")


def printer_answer(address, sdp):
    origin = f"http://{address}:8000"
    offer = base64.b64encode(json.dumps({"type": "offer", "sdp": sdp}).encode("utf-8"))
    connection = http.client.HTTPConnection(str(address), 8000, timeout=10)
    try:
        connection.request("POST", "/call/webrtc_local", offer, {
            "Content-Type": "plain/text",
            "Origin": origin,
            "Referer": f"{origin}/",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"The printer’s WebRTC endpoint returned HTTP {response.status}.")
        payload = response.read(MAX_BODY + 1).strip()
    except (OSError, http.client.HTTPException) as error:
        raise RuntimeError("The printer did not complete the WebRTC request on port 8000.") from error
    finally:
        connection.close()
    if not payload or len(payload) > MAX_BODY:
        raise RuntimeError("The printer returned an empty or oversized WebRTC answer.")
    try:
        answer = payload.decode("utf-8") if payload.startswith(b"v=0") else (
            json.loads(base64.b64decode(payload, validate=True))["sdp"]
        )
    except (UnicodeError, binascii.Error, ValueError, TypeError, KeyError) as error:
        raise RuntimeError("The printer’s response did not contain a readable WebRTC answer.") from error
    if not isinstance(answer, str) or not answer.startswith("v=0"):
        raise RuntimeError("The printer’s response did not contain an SDP answer.")
    return answer


class TestPage(BaseHTTPRequestHandler):
    def send_data(self, code, content_type, payload):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, code, data):
        self.send_data(code, "application/json", json.dumps(data).encode("utf-8"))

    @property
    def local_host(self):
        return f"127.0.0.1:{self.server.server_port}"

    def do_GET(self):
        if self.headers.get("Host") == self.local_host and self.path == "/":
            self.send_data(200, "text/html; charset=utf-8", PAGE)
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/offer" or self.headers.get("Host") != self.local_host or (
            self.headers.get("Origin") != f"http://{self.local_host}"
        ):
            self.send_json(403, {"error": "Open the test from its local browser window."})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= MAX_BODY:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            address = ipaddress.IPv4Address(data["address"])
            sdp = data["sdp"]
            if not address.is_private or address.is_unspecified or address.is_multicast:
                raise ValueError
            if not isinstance(sdp, str) or not sdp.startswith("v=0"):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            self.send_json(400, {"error": "Enter the printer’s local IPv4 address and try again."})
            return
        try:
            self.send_json(200, {"sdp": printer_answer(address, sdp)})
        except RuntimeError as error:
            self.send_json(502, {"error": str(error)})

    def log_message(self, format_string, *args):
        pass


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), TestPage) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"K1 Max camera test is running at {url}", flush=True)
        print("Press Ctrl+C here to stop the test.", flush=True)
        webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
