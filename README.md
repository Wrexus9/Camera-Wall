# Camera Wall

Camera Wall is a desktop viewer for Tapo cameras, Creality and FlashForge Creator 5 Pro printer cameras, and Android phones running IP Webcam. It displays their video feeds together over your local network. The desktop app checks GitHub for software updates and can submit public issues.

## Screenshots

Both screenshots use generated demo feeds.

### Desktop dashboard

![Camera Wall desktop dashboard with the camera group sidebar and two demo feeds in a resizable layout](docs/screenshots/desktop-dashboard.png)

### Mobile viewer

<img src="docs/screenshots/mobile-viewer.png" alt="Camera Wall mobile viewer in portrait mode with streaming controls and two demo feeds" width="360">

## Install on Windows

Download **Camera_Wall_Setup_x64.exe** from [GitHub Releases](https://github.com/Wrexus9/Camera-Wall/releases/latest). Run the installer, then start Camera Wall from the Start menu. The installer includes Python. The first launch uses the internet to set up the local environment and fetch FFmpeg if needed.

If you are moving from the earlier private build, close it and back up `%LOCALAPPDATA%\CameraWall` before removing it. Install the GitHub build and use the same Windows account to pick up camera settings and remembered passwords. The installer and its uninstaller leave the settings and Windows Credential Manager entries in place.

## Run from source on Windows

1. Extract the whole ZIP into a folder you can write to. Keep its files together.
2. If you need Python, install [Python 3.12 or newer](https://www.python.org/downloads/windows/) with Tcl/Tk and pip. The launcher can use either the `py` launcher or `python` on PATH.
3. Double-click **Launch-Camera-Wall.cmd**. It sets up a virtual environment and downloads Pillow and a Python package that contains the Windows FFmpeg executable. This needs internet access on the first run. If you used an earlier Camera Wall release, you can extract this update over it and run the launcher again. Existing camera settings are saved separately.
4. Choose **Demo** to test playback. To add the K1 Max, use **Add camera → Creality K1 / K1C / K1 Max**.

**Portable FFmpeg option.** If you already downloaded a Windows FFmpeg build, extract the archive and select `bin\ffmpeg.exe` under **Setup → Browse**. If you downloaded a standalone build, you can also copy just `ffmpeg.exe` next to `Launch-Camera-Wall.cmd`. The ZIP and 7z builds are portable and run after extraction. [FFmpeg Windows builds](https://ffmpeg.org/download.html#build-windows)

## Add a Tapo camera

Use this preset with RTSP-capable models. The battery-powered Tapo C402 does not expose a direct RTSP feed. [TP-Link supported models](https://www.tp-link.com/us/support/faq/2680/)

1. In the Tapo app, open the camera's **Device Settings → Advanced Settings → Camera Account**. Create or find the local camera account. This is a separate credential from your TP-Link login.
2. In Camera Wall, choose **Add camera → Tapo**. Enter a display name, the camera's local IP address, and its Camera Account username and password.
3. Select **Main lens · high** for detail or **Main lens · low** for a lighter feed. Select a telephoto profile only if your dual-lens model supports it. Compatibility and stream paths depend on the model. [TP-Link RTSP and ONVIF guide](https://www.tp-link.com/us/support/faq/4465/)

Camera Wall saves camera names, addresses, profiles, and usernames locally. On Windows, select **Remember password** when adding or editing a camera to start its feed automatically on future launches. Camera Wall stores the password in Windows Credential Manager under your Windows account on this PC. Clear **Remember password** and save, or remove the camera, to delete its saved password. Cameras without a saved password prompt you to **Sign in** when the app reopens.

For a Tapo pan/tilt camera such as the C220, click its feed to enter Focus. **Left**, **Up**, **Down**, and **Right** appear if the camera advertises supported ONVIF movement. Each press nudges the camera using the same local Camera Account over port 2020. The live feed continues over RTSP.

Enter credentials in the username and password fields. A token in a custom URL would be saved with the address in the settings file.

## Add an Android phone camera

1. Install [IP Webcam](https://play.google.com/store/apps/details?id=com.pas.webcam) on each phone. Connect it to the same local network as the PC, open the app, and tap **Start server**. Local Wi-Fi streaming works without an Ivideon account.
2. Open **Add camera → Android phone · IP Webcam** in Camera Wall. Give the phone a display name and enter the address shown in IP Webcam (for example, `http://192.168.1.50:8080`). The preset opens its `/video` feed. Use each phone’s own address. Leave the login fields empty unless you set a local login in IP Webcam.
3. Choose **Printers** for a phone watching a 3D printer, or select another group. The phone supports the same optional video filters and motion recording as other live streams.

Start with the rear camera at 720p. Leave IP Webcam’s server running when you want a feed. If a phone stops streaming whenever its screen locks, check that phone’s app battery settings. To check a blank tile, open the address with `/video` appended in a browser on the PC. If the browser also fails, confirm the phone’s server is running and its Wi-Fi address hasn’t changed.

## Add a Creality printer camera

1. Make sure the camera is enabled and visible in Creality Print or your printer's web interface. Your PC and printer need to be able to reach each other.
2. Choose **Add camera → Creality K1 / K1C / K1 Max**, enter the printer's local IP address, and try **Direct camera · port 8080** first. It uses `http://PRINTER-IP:8080/?action=stream`. Leave credentials blank unless the stream requires them.
3. If you use Fluidd or Mainsail, try the matching profile. For other printer models or a different camera setup, choose **Custom stream URL** and paste the actual video stream URL. If your firmware only provides the proprietary Creality camera feed, Camera Wall needs a direct RTSP or HTTP(S) feed to display it. [Creality camera connection guide](https://help.simplyprint.io/en/article/creality-k1-k1c-k1-max-ke-and-k2-simplyprint-client-or-klipper-and-the-camera-p0bwte/)

### K1 Max works in Creality Print but port 8080 is unavailable

Some K1 Max firmware serves a local WebRTC camera feed. Camera Wall can use it through go2rtc. This setup runs on the PC and needs no printer firmware changes.

1. Download the [go2rtc release for Windows](https://github.com/AlexxIT/go2rtc/releases/latest). Choose `go2rtc_win64.zip` for 64-bit Windows on Intel or AMD, or the matching ARM or 32-bit ZIP. Use version 1.9.10 or later.
2. Extract `go2rtc.exe` next to `Launch-Camera-Wall.cmd`. Camera Wall starts and stops the bridge when needed.
3. Edit the K1 Max camera. Select **Creality K1 / K1C / K1 Max → K1 Max WebRTC · requires go2rtc**. Enter the printer’s local IP, leave username and password blank, and save.

The bridge connects to the printer on port 8000 and exposes its converted feed only on the PC’s loopback interface. On Linux, put the executable on PATH or name it `go2rtc` and place it next to `camera_wall.py`. [go2rtc Creality support](https://go2rtc.org/internal/webrtc/)

If Camera Wall and go2rtc’s viewer both show no frames, close Camera Wall, Creality Print, and any standalone go2rtc instance. Double-click **Test-K1-Max-Camera.cmd**, enter the printer’s local IPv4 address in the browser, and select **Test camera**. The test sends a video-only WebRTC offer directly to the printer and shows whether it answers or delivers video. Press **Ctrl+C** in the test window when finished.

## Add a FlashForge Creator 5 Pro camera

1. Make sure your PC can reach the printer on your local network.
2. In Camera Wall, choose **Add camera → FlashForge Creator 5 Pro**. Enter a display name and the printer's local IP address. Leave the username and password blank for the standard camera stream.
3. Save the camera. It appears in **Printers** when the camera group is set to **Automatic**.

The preset opens `http://PRINTER-IP:8080/?action=stream`. If the feed is blank or choppy, try the same URL in VLC to check playback directly from the printer.

## Use the dashboard

- Leave the layout on **Auto**, or choose one to four columns.
- Desktop layouts put cameras receiving video ahead of cameras without a feed. In a fitted layout such as **2 × 2**, the first page fills with live feeds before showing offline tiles. **Hide offline cameras** removes those tiles from the grid.
- Click a feed once to enlarge it. Click the enlarged feed or press **Esc** to return to the grid.
- Camera Wall remembers the main window's size when you close it. On Windows, it also remembers whether the window was maximized.
- A live tile shows its estimated incoming video bitrate in kb/s or Mb/s. The reading measures compressed video payload and excludes audio and network overhead.
- A feed retries automatically after it drops. Use **Retry** to try immediately or **Edit** to correct its settings.
- Grid previews are rendered at 1280 × 720 and Focus previews at 1920 × 1080, at the configurable desktop target (5–30 FPS). Visible detail depends on the camera's selected stream. Switching modes briefly reconnects the focused camera to change preview quality.
- Open **Edit → Video filters** to enable **Sharpen** for mild edge enhancement or **Denoise** to smooth grain in low-light video. Both options are off by default and saved per camera. If both are on, Camera Wall denoises first.

On Linux, install Python 3.12+, Tkinter, and FFmpeg using your distribution's packages. With those in place, run:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python camera_wall.py --demo
```


## Motion recording

- Open **Edit** on a camera, check **Record on motion**, choose sensitivity, and save. This is off by default. Clear it and save to stop recording that camera. **REC** appears on the tile while a clip is being written.
- Camera Wall saves video-only 720p MP4 clips. It includes up to two seconds before the trigger and keeps the clip open for ten seconds after the last detected movement. Long events are split into clips of about ten minutes. Disconnecting, switching to or from Focus for that camera, or closing Camera Wall ends its current clip.
- New clips go into a folder per camera under **Videos → Camera Wall**. Change the main folder in **Setup → Motion clips folder**. The camera folders have a name and an ID so cameras with the same name can save separately. Motion recording runs while Camera Wall is open and connected to the source. Demo feeds do not record.

- Select **Recordings** on a camera tile to see its 50 most recent clips in the sidebar, with the recording time, duration, and file size. Select **Open folder** to open that camera's save folder. Earlier clips saved in the main folder still appear in the list. Clips without a camera ID are matched by camera name when that name is unique. Selecting a clip shows its motion-trigger image or a frame from the recording. Double-click a clip or choose **Play clip** to open it in your default video player.
- In **Setup → Keep recordings for**, enter the number of days to retain finished clips across all cameras. Camera Wall previews the number of expired clips before saving a new limit. Each time the app opens, it permanently deletes expired Camera Wall clips from the configured folder based on their recording time. Leave the field blank to keep clips indefinitely.

## Camera groups

- The **Cameras** list in the sidebar shows every saved camera across groups. Green names indicate cameras receiving video, and red names indicate cameras without a live feed. Live cameras appear first. Double-click a camera to edit it, even if its tile is hidden.
- Use **Camera group** below the header to switch between **All**, **Security**, **Printers**, and your own groups. The selection is restored when Camera Wall reopens.
- In **Edit**, choose a group or type a new group name. **Automatic** puts Tapo cameras in **Security**, Creality and FlashForge presets in **Printers**, and Android phones and custom URLs in **Ungrouped**. Assign a printer using a custom URL to **Printers** manually.
- Hiding a group pauses cameras that only display live video. Cameras with motion recording enabled stay connected and can save clips in the background.

## Holiday themes

In **Setup → Holiday themes**, turn on the feature and check the holidays you want. It starts off. Choose a theme from the preview menu to try it on any date. Enabled themes appear automatically around desktop camera tiles using the PC's local date. Thanksgiving follows the U.S. calendar, and Easter follows the Western Gregorian calendar. The decorations are drawn separately from the video and recordings.


## App updates and support

Camera Wall checks the latest stable GitHub Release on launch. In **Updates**, select **Check for updates** to check manually. When you approve an update, Camera Wall downloads the versioned update ZIP, verifies its SHA-256 digest from GitHub, and restarts. The **Check GitHub for updates on launch** checkbox controls the startup check.

The [release history archive](docs/release-history/README.md) covers versions 1.0.0 through 1.2.12. Current releases and their notes are on [GitHub Releases](https://github.com/Wrexus9/Camera-Wall/releases).

To report a problem, choose **Report a bug**, review the public report details, and submit it directly. Use your own fine-grained GitHub token scoped to this repository with Issues write permission. GitHub controls whether your account can create a token for the repository. If token setup is unavailable, use **Review on GitHub** to open the prefilled report and submit it with your GitHub account. **Remember token on this PC** stores it in Windows Credential Manager. Camera Wall includes its version, OS version and current layout. Keep credentials, IP addresses, screenshots and private details out of your description.

For maintainers, the Windows build workflow packages the installer and the separate update ZIP. Run it manually to test packaging, or push a stable `v<version>` tag matching `version.json` to publish both assets in a GitHub Release.

Use **Manage groups** in the sidebar to create, edit, or remove custom camera groups. Cameras can appear in multiple groups. **Collapse** switches to a narrower sidebar that keeps the logo and main controls. Tools open in a wider sidebar panel. Select **Back** or press **Esc** to return to the controls.

## Private mobile viewer

In Setup, enable private mobile viewer and enter the exact Tailscale login used on your phone. The server listens only on 127.0.0.1:8765 and requires the identity header injected by Tailscale Serve. Do not publish this port through Funnel or another proxy. Run in PowerShell:

```
tailscale serve --bg --https=8443 http://127.0.0.1:8765
```

Open the HTTPS URL printed by Serve in Firefox on Android while connected to the same tailnet. Choose Install from the Firefox menu. Camera Wall must remain running and the PC awake. The mobile viewer offers independently selectable quality, stream method (JPEG polling, continuous MJPEG, H.264, experimental WebRTC) and target rate (1, 2, 5, 8, 10, 15, 20 or 30 frames per second) and keeps all saved camera feeds connected while enabled. It measures transferred stream payload bandwidth and supports camera rotation and read-only playback of finished motion clips. The browser receives camera names, IDs, group names, status and images. The service worker uses live navigation and shows an offline message rather than an old cached interface. Disable mobile access in Setup to stop the web server.

To start Tailscale and Serve alongside Camera Wall, enable **Start Tailscale and Serve when Camera Wall opens** in Setup. The installed client must already be signed in and HTTPS must be enabled. The viewer checks for existing Serve configuration on port 8443. It leaves the background Serve configuration in place when the app exits, but closes the local camera server.

For experimental WebRTC, choose **Setup → Install optional WebRTC support** on the desktop and restart Camera Wall. WebRTC uses encrypted peer media over the tailnet, with no public STUN/TURN servers. Direct UDP reachability and Windows firewall permissions may affect it. If it does not connect, choose MJPEG, JPEG, or H.264 instead. H.264 requires browser Media Source support and an FFmpeg build with libx264. All modes are capped by the desktop Mobile maximum FPS setting; actual unique frames depend on source and available resources. Mobile resolution, JPEG quality, H.264 CRF and WebRTC initial bitrate are independent. WebRTC remains adaptive and may reduce its bitrate. Changes apply live to mobile tiles only.

Experimental WebRTC uses the Serve proxy’s forwarded tailnet IPv4 address, verifies it via Tailscale whois against the configured login, and attempts the viewer’s UDP host candidate ports on that verified address only. The viewer displays accepted/offered and mapped ICE counts; support remains dependent on browser and VPN UDP reachability.

Setup → Video frame rates independently sets desktop display FPS, recording FPS, and the maximum mobile FPS. The decoder runs at the highest applicable setting, so enabling mobile access with a 30 FPS maximum can increase CPU load even with no connected phone. Desktop and recording default to 10 FPS; mobile maximum defaults to 30 FPS. Changing desktop limits reconnects feeds.

Setup → Prefer NVIDIA NVENC for H.264 and clips is optional. Test NVIDIA performs a real hardware encode, not merely an encoder listing. If unavailable, Camera Wall uses software; if a hardware recording fails after startup, that clip may be lost and subsequent recordings use software. The mobile H.264 tile displays the actual encoder. WebRTC, JPEG, MJPEG and camera decoding remain on their existing software paths. Firefox WebRTC now attempts private STUN discovery on an ephemeral Tailscale-only UDP socket, restricted to the verified viewer address and time-limited responses; no external STUN or TURN is used. Firefox remains experimental. Temporary catalog failures retain the camera layout while reconnecting.

The mobile viewer saves Hide offline and streaming settings in the browser/PWA storage. With a camera focused or cycle mode enabled, the video fits the dynamic viewport in either orientation. Use Settings to temporarily show the controls, and Back to grid to return. Select Home Wi-Fi, Cellular or Low bandwidth presets and optionally customize them with Save profile. Timeout sets HTTP request/stall tolerance, Retry delay governs individual stream recovery. Optional adaptive H.264 establishes a quality-dependent bitrate cap and reduces that cap on stream failures; it does not continuously change a healthy stream or guarantee exact throughput. Changing settings resets the adaptive cap. Per-camera statistics show estimated received bitrate, received/displayed FPS and recovery attempts.

In the desktop **Main + 3** or **2 × 2** group layouts, drag the horizontal and vertical dividers between tiles to resize adjacent feeds. Proportions, selected layout and main camera are saved per group; use **Reset sizes** to restore default proportions. The fitted layouts use only occupied rows and remain within the viewport.

Desktop tiles now use the full video canvas. Camera names, bitrate and recording/live status are rendered as compact overlays. The action buttons appear when hovering over the feed and hide after roughly 650 ms off the feed; keyboard focus also reveals them. Clicking the video continues to toggle focus.
