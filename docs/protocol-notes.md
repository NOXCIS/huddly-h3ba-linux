# H3BA protocol reverse-engineering notes

The Windows-side software stack (Camera Service MSI) has been fully
reverse-engineered with IDA — see
[huddly-windows-stack-re.md](huddly-windows-stack-re.md). Short version:
Huddly's own "virtual camera" driver is userspace-fed MJPEG over private
IOCTLs, which is the same architecture as our relay + v4l2loopback stack.

## BREAKTHROUGH: LAN7800 chipset

Analysis of the Huddly Camera Service MSI (v9.1.2) shows the H3BA "USB to PoE Adapter" uses:

- **`lan7800-x64-n650f.sys`** — Microchip LAN7800 USB-Ethernet driver
- **`base-x64.inf`** — Huddly BASE driver setup (binds LAN7800 to Huddly USB IDs)
- Custom USB ID **`2bd9:ba5e`** (not standard Microchip `0424:7800`)

**Linux fix:** bind the in-kernel **`lan78xx`** driver via `new_id`:

```bash
sudo modprobe lan78xx
echo 2bd9 ba5e | sudo tee /sys/bus/usb/drivers/lan78xx/new_id
```

Or run `sudo driver/install-h3ba.sh` for persistent udev/modprobe setup.

Vendor control `GET 0xC0/0` returns firmware bytes `05 0f 16 00` (likely v1.6.5).

## Virtual UVC gadget (optional webcam surface)

`driver/huddly-uvc-gadget.sh` + `tools/h3ba-uvc-gadget-feed.py` + the DKMS
`usb_f_uvcbulk` function expose a second camera that apps see as a *real USB
webcam* (`2bd9:ba60`, bulk endpoints via dummy_hcd). It now has Huddly
extension-unit parity: the two official XUs (autozoom `f6acc829-…` unit 4,
genius `a8bd5df2-…` unit 5) plus camera-terminal zoom absolute mapped to
`V4L2_CID_ZOOM_ABSOLUTE`. Control values are served by the feeder from a
local cache; see [huddly-windows-stack-re.md](huddly-windows-stack-re.md)
for the full control map and the configfs pitfalls. Test with
`sudo python3 tests/virtual-xu-check.py`.

## Known facts

- USB 3.0 SuperSpeed required for reliable operation (per Huddly release notes).
- Device uses **vendor-specific** interface class `0xff` at the USB descriptor level, but the chip is LAN7800.
- Three endpoints: bulk IN, bulk OUT, interrupt IN (16-byte status channel) — handled by stock `lan78xx` as Ethernet.
- Stock Linux does not list `2bd9:ba5e` in the `lan78xx` ID table; after `install-h3ba.sh`, `new_id` binds it.
- Official Windows stack: Network Adapter driver + Virtual IP Camera driver + Huddly Camera Service.

## Architecture (working path)

The H3BA is a standard LAN7800 USB-Ethernet bridge, not a custom bulk video protocol.
Bulk endpoints carry Ethernet frames; Linux needs no USBPcap framing RE for bring-up.

Treat the H3BA as a LAN7800 USB-Ethernet link: bind `2bd9:ba5e` to `lan78xx`, bring up
link-local networking (`169.254.1.1/16`), discover the camera with WS-Discovery
(`tools/h3ba_discover.py`), and stream via RTSP (`main-video` on port 554). Use gRPC
(port 50051) only for control and format discovery — not for video. For desktop apps,
rely on `h3ba-relay` (single RTSP owner → v4l2loopback “Huddly L1” + local MJPEG).

Remaining work is productization: upstream the USB ID into `lan78xx`. The
relay's reconnect ladder, PipeWire rescans, and drain-loop hardening are
done (see the drain-loop and wedge sections below); keep Secure Boot /
v4l2loopback docs current.

## Relay latency and the burned-in clock

`h3ba-relay-supervisor.py` can burn a wallclock into every frame
(`H3BA_BURN_TIME=1`; off by default). The on-screen time vs a viewer's
clock measures end-to-end latency directly, in the camera app itself.

Field lessons (2026-10-05):

- **ffmpeg `-vf` is a per-output option.** In the relay pipeline it must
  be repeated for both `-f v4l2` and `-f mjpeg` outputs, otherwise later
  outputs carry unfiltered frames. The mjpeg copy must not force
  `format=yuyv422` (limited-range luma makes `-f mjpeg` frames decode
  too dark and trips the black-frame rejection).
- **The camera can accumulate a huge internal buffer.** Observed: frames
  served 57 minutes behind live, advancing in slow motion (~10 content
  seconds per wall minute) while the encoder kept producing. RTSP session
  restarts and network bounces do **not** flush it — only a camera power
  cycle does (unplug/replug the H3BA, or reboot the host). If the burned
  clock drifts ever further behind, power-cycle the camera.
- **Wedge mode: the camera can start replaying one frame forever.** It
  keeps sending packets at ~14 fps, so the stream looks alive, but the
  video is a frozen still. Confirmed 2026-10-05: raw RTSP decoded to
  lossless PNG had **zero changed pixels across 45 frames** (a real sensor
  always shows noise). Root cause: the camera's queue wedges when its RTSP
  consumer stalls, and then it replays its buffer — USB re-enumeration and
  `authorized` toggles do not help (PoE stays up). Only a VBUS/PoE cut
  clears it: unplug/replug the H3BA, or reboot the host. Symptom-wise, the
  wedge also freezes the relay's burned clock in the duplicated frame.
- **Never let the v4l2loopback output share a process (or a filter graph)
  with the RTSP->MJPEG path.** A loopback write blocks whenever the
  loopback has no reader; with both outputs in one ffmpeg, that blocked
  the RTSP drain too, which is exactly what wedges the camera (above).
  The supervisor now feeds `/dev/video10` from a separate sacrificial
  mirror process that reads the relay's own `/stream.mjpg`, so a blocked
  loopback can never stall the RTSP session again.
- **A dead RTSP session makes ffmpeg replay its last frame forever.**
  Confirmed 2026-10-05 with strace: when the TCP session dies without a
  clean EOF (camera reboot, network blip), ffmpeg's MJPEG output stage
  keeps re-writing the *same* encoded frame to stdout at the nominal
  rate (muxer thread in a tight write loop, zero input reads). The
  supervisor's frame counter therefore keeps ticking at ~14 fps and
  `/status.json` stays `"live": true` while `frame.jpg` is a still —
  counter-based watchdogs cannot see this, and the burned clock is
  frozen inside that last frame, so it looks identical to the camera
  wedge. The fix for this variant is cheap: restart the pipeline
  (`systemctl restart h3ba-relay`) — the camera itself is healthy, no
  power cycle needed. Distinguish the two freeze modes by comparing
  frame *content* across a few seconds (a live sensor always shows
  noise): if a fresh session still replays one frame, it is the camera
  wedge. The supervisor should do this content check itself, not count
  frames.
- **Changing resolution needs a monitor rescan, in the right order.**
  PipeWire caches the v4l2 node's format. After a size change, apps that keep
  their old view read 1080p YUYV as 1280x720: the picture tears and appears
  doubled while the frame rate stays a healthy 30fps. A scan that races ahead
  of the producer's `S_FMT` caches the old size just the same. The supervisor
  persists the advertised format in `/run/huddly-h3ba/loopback-format` and
  forces `notify_desktop()` when it changes; manual repair order: close the
  app, restart the relay (mirror applies the new format), then restart
  pipewire+wireplumber (enumeration sees it), then reopen the app.
- **There is a software reset after all: gRPC `Reset` on port 50051.**
  Contrary to the earlier "only 554 answers" note, `169.254.245.227:50051`
  accepts gRPC. `huddly.HuddlyService/Reset` (empty request → `DeviceStatus`,
  this is the SDK's `IDevice.Reboot`) reboots the camera in ~30 s: uptime
  resets, wedge state cleared, no hardware access needed. Verified
  2026-10-05. Get `huddly.proto` from the `Huddly.CameraProto` NuGet
  package; after a reset the RTSP session is gone, so also restart the
  relay pipeline (the supervisor cannot detect the dead session on its
  own yet). USB re-enumeration / `authorized` toggles still do nothing
  (PoE stays up); a real VBUS/PoE cut remains the fallback.

## Drain-loop invariant and content-based freeze detection (2026-10-05)

The relay's frame-quality gate must never block the RTSP drain loop. The
original implementation walked every pixel of every 720p frame in Python
(~1M iterations per frame) inside the reader thread; that throttled the
drain to a few fps, backed frames up in the camera's queue, and produced
exactly the slow-motion replay above (and eventually the wedge). The check
now computes its statistics from PIL C-level histograms (~7 ms/frame at
720p, identical verdicts), so the drain keeps up at 30 fps. Anything
frame-rate-proportional in the drain path must stay C-level (PIL, numpy)
or move off the reader thread entirely.

Arrival counters cannot see either freeze mode (dead-session replay or
camera wedge), so the reader also tracks consecutive byte-identical
accepted frames: both freeze modes make ffmpeg re-emit the exact same
encoded frame. When the identical streak reaches `H3BA_FREEZE_FRAMES`
(default 90, ~3s at 30fps), the supervisor restarts the RTSP session once
immediately; if a fresh session is still frozen, the log points at the
gRPC `Reset` / power-cycle options, and `status.json` exposes the streak
as `identical_frames`. Real sensor noise keeps live frames distinct, so
the check does not false-positive on a static scene.

- `H3BA_STALL_TIMEOUT` (default 8s): no-data watchdog; the first stall
  restarts immediately, repeat stalls feed the cooldown ladder.
- A 60s no-acceptable-frames bound covers broken streams without churning
  sessions over a dark scene.
- `H3BA_JPEG_Q` (default 3): MJPEG quality; the old `-q:v 5` was visibly
  lossy through the loopback mirror.
- `H3BA_BURN_TIME=1` enables the burned clock (latency debugging).

## Avoiding the camera wedge

- Keep exactly one RTSP client, draining continuously (the supervisor's
  single-output pipeline does this).
- Never open `/dev/video10` with a client that can block (the mirror is
  designed to absorb that).
- For manual debugging, prefer `curl .../frame.jpg` or `/stream.mjpg`
  against the relay, **not** a second RTSP connection: a competing RTSP
  client kills the supervisor's session and risks the wedge.
- If the picture freezes while packets keep arriving, there are two
  freeze modes to tell apart (see field lessons above): a dead RTSP
  session that ffmpeg papers over by replaying its last frame (restart
  the relay pipeline), or the camera wedge itself (power-cycle the
  camera, or reboot it with the gRPC `Reset` on port 50051). Ports
  22/80/443 are closed; 50051 (gRPC) and 554 (RTSP) answer.

## Camera IP stack (once network works)

| Port | Protocol |
|------|----------|
| 3702 | WS-Discovery |
| 554 | RTSP |
| 50051 | gRPC (Huddly SDK) |

Use the Huddly CLI/SDK for control; use RTSP or a v4l2loopback relay for generic video apps.

## USB IDs observed

| Device | VID:PID |
|--------|---------|
| H3BA USB to PoE Adapter | `2bd9:ba5e` |
| H3SA USB Adapter (UVC) | `2bd9:ba01` |
| Huddly L1 (camera USB) | `2bd9:a032` |
