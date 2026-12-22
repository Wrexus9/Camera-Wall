# Camera Wall release history

This archive records the changes published on the original Camera Wall Updates site for versions 1.0.0 through 1.2.12.

The first published GitHub release is [1.3.1](https://github.com/Wrexus9/Camera-Wall/releases/tag/v1.3.1). For current downloads and release notes, see [GitHub Releases](https://github.com/Wrexus9/Camera-Wall/releases).

## 1.2.12

- Fixed desktop focus in 2 × 2 and Main + 3. Clicking a camera enlarges the running preview, and a temporary stream interruption keeps the selected tile focused.

## 1.2.11

- Fixed the desktop Cycle mode seconds-per-camera input colors, including its text, arrows, cursor, and focused/selected states.

## 1.2.10

- Removed desktop camera tile header and footer strips. Names, recording/live status, bitrate and controls now appear in compact overlays on the video.
- Camera action controls appear on hover or keyboard focus and hide after a short delay when the pointer leaves. Fitted and focus layouts reclaim the former header/footer height.

## 1.2.9

- Added draggable horizontal and vertical dividers to desktop Main + 3 and 2 × 2 layouts, with proportional tile sizing and independent saved group layouts, main cameras, and reset sizes.
- Fixed unused rows in fitted layouts: secondary feeds fill the available column height when fewer cameras are present.

## 1.2.8

- Mobile camera group selection now persists across PWA launches, restoring after the camera catalog loads and falling back to All when the group no longer exists.

## 1.2.7

- Mobile focus and cycle modes now fit a single video within the portrait or landscape viewport, with a compact Back/Settings bar. Persisted Hide offline preference across PWA launches.
- Added saveable Home Wi-Fi, Cellular and Low bandwidth streaming profiles, configurable request/stall timeout and retry delay, and per-camera received FPS, bitrate and reconnect statistics.
- Added optional conservative adaptive H.264 bitrate caps which reduce the requested bitrate on individual stream failures and reconnect without disturbing other cameras.

## 1.2.6

- Added opt-in NVIDIA NVENC H.264 encoding for mobile H.264 streams and motion recordings, with an actual hardware encode test and software fallback.
- Added experimental Firefox private STUN candidate discovery over Tailscale, while retaining the working Edge negotiation path.
- Fixed mobile camera tiles disappearing during transient catalog failures; reserved status request capacity and added a short offline grace period.

## 1.2.5

- Added independently configurable desktop, motion-recording and mobile maximum frame rates up to 30 FPS. Mobile viewers can select 1–30 FPS within the configured ceiling.
- Added independent mobile resolution up to 720p, JPEG quality, H.264 compression and experimental adaptive WebRTC initial bitrate controls. Improved stream pacing and recording timestamps.

## 1.2.4

- Experimental WebRTC now verifies the viewer’s Tailscale address and maps masked UDP host candidates to that address, without accepting LAN or public addresses. Added candidate-mapping diagnostics.

## 1.2.3

- Improved experimental WebRTC ICE negotiation for masked browser candidates, keeping the private Tailscale-only policy. Added actionable connection diagnostics.
- Added mobile version indicator and network-only PWA navigation to prevent stale interfaces when switching networks.

## 1.2.2

- Added mobile stream method selection: JPEG polling, continuous MJPEG, H.264 and experimental WebRTC.
- Quality and target FPS can now be adjusted independently on the fly and are remembered on the phone. Added optional desktop WebRTC setup.

## 1.2.1

- Mobile viewer now supports 2, 5 and 8 fps quality presets, remote bandwidth readings and camera cycle mode.
- Added read-only recording playback with seeking and optional Tailscale Serve autostart.

## 1.2.0

- Added an opt-in, read-only mobile PWA for private Tailscale access.
- Mobile viewing supports camera groups, offline filtering and tap-to-focus live previews.

## 1.1.1

- Added a FlashForge Creator 5 Pro preset for the local MJPEG camera feed.

## 1.1.0

- Added window-fitting 2 × 2 and Main + 3 layouts with pagination.
- Added Cycle mode to show one camera at a time with a configurable interval.

## 1.0.18

- Groups can hide cameras until they are receiving video. Hidden cameras continue reconnecting.

## 1.0.17

- Create custom camera groups with overlapping memberships from Manage groups.
- Dashboard controls are in a collapsible sidebar with the Camera Wall logo.

## 1.0.16

- Added four hidden surprises in Camera Wall and Demo mode.

## 1.0.15

- Startup checks run quietly and open the update page only when a newer release is available.

## 1.0.14

- Pinning the installed Camera Wall window to the Windows taskbar now targets CameraWall.exe.

## 1.0.13

- Camera Wall shows its logo in the Windows title bar and taskbar.

## 1.0.12

- Camera Wall remembers its window size and whether it was maximized on Windows.
- Click a feed once to focus it and click it again to return to the grid.

## 1.0.11

- Added optional recording retention in Setup. Expired finished clips are removed when Camera Wall opens.

## 1.0.10

- Updates open in your regular browser by default. On Windows, the in-app update window is optional and falls back to the browser if it fails to start.

## 1.0.9

- Camera tiles show the estimated incoming video bitrate next to each camera name.

## 1.0.8

- On Windows, Camera Wall opens the update site in its own window. The Updates dialog also offers a browser option for sign-in or troubleshooting.

## 1.0.7

- The Updates window shows what's new in the installed version.
- The Recordings and Updates windows open centered over Camera Wall.

## 1.0.6

- After an automatic update, the browser tab closes once Camera Wall confirms the new version has started, where the browser permits it. Added version history to the Camera Wall Updates site.

## 1.0.5

- Added the installed version to the Camera Wall window title.

## 1.0.4

- Added automatic update checks and installation on launch, with an option to turn them off under Updates.

## 1.0.3

- Kept tiles within the viewing area in one-column mode.

## 1.0.2

- Limited Recent recordings to one window per camera. Fixed the maximized single-tile layout and prevented scrolling above the first tile.

## 1.0.1

- Added a per-camera Recordings button. Recent clips open in your default video player.

## 1.0.0

- Initial versioned release with the camera wall, camera groups, motion-triggered recording, Android IP Webcam support, and browser-assisted updates through a private site.
