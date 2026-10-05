# Huddly H3BA Linux Driver

Linux support for the **Huddly Network Adapter** (model **H3BA**, USB `2bd9:ba5e`).

## Status: working

The H3BA is a **Microchip LAN7800** USB-Ethernet bridge (confirmed from Huddly's Windows
driver package: `lan7800-x64-n650f.sys` + `base-x64.inf`). Linux already ships the
`lan78xx` driver — we only need to register Huddly's USB ID.

| Device | USB ID | Linux driver | Status |
|--------|--------|--------------|--------|
| H3BA Network Adapter | `2bd9:ba5e` | `lan78xx` + `new_id` | **Working** |
| H3SA USB Adapter | `2bd9:ba01` | `uvcvideo` (standard UVC) | **Working** (no custom driver) |

## Quick install

```bash
sudo driver/bootstrap-h3ba.sh   # apt deps + install (recommended)
# or, if deps already installed:
sudo driver/install-h3ba.sh
```

This installs udev/modprobe rules, binds `2bd9:ba5e` to `lan78xx`, loads
`v4l2loopback` as **Huddly L1** (`/dev/video10`), starts `h3ba-relay`, and
(optionally, if the DKMS build succeeds) sets up a **virtual USB UVC gadget**
so the camera additionally enumerates as USB device `2bd9:ba60` in `lsusb`
and binds to `uvcvideo` like a real webcam.
You get a network interface (`huddly0`, or `enx…` until re-plug) with
**169.254.1.1/16** so the camera is reachable on the link-local subnet.

## View the camera (H3BA path)

The H3BA presents the L1/S1 as an **IP camera**, not a UVC webcam. The `h3ba-relay`
systemd service bridges it into a normal webcam device automatically.

```bash
# Cheese, Firefox, OBS — use "Huddly L1" like any USB webcam
cheese

# Browser view (no extra RTSP session — reads from the relay)
./tests/rtsp-browser-view.py
```

### Plug and play

After a one-time setup, no commands are needed — ever:

```bash
sudo apt install dkms linux-headers-amd64 v4l2loopback-dkms v4l-utils ffmpeg python3-pil
sudo driver/install-h3ba.sh          # driver + network + relay + loopback config
sudo mokutil --import /var/lib/dkms/mok.pub && sudo reboot   # Secure Boot only
```

Or one shot: `sudo driver/bootstrap-h3ba.sh`

From then on, plugging in the H3BA makes **Huddly L1** appear as a regular
USB webcam (`/dev/video10`) in Cheese, Firefox, OBS, and everything else —
the same experience as the H3SA, and the same architecture Huddly itself
uses on Windows (`base-x64.inf` network adapter + `huddlyipcam.sys` virtual
camera + camera service; see `docs/protocol-notes.md`).

The `h3ba-relay` systemd service is the **sole owner** of the camera's single RTSP
session. It decodes once and duplicates frames to:

- **v4l2loopback** `/dev/video10` ("Huddly L1") — Cheese, Firefox, OBS via PipeWire
- **local MJPEG** `http://127.0.0.1:8766/frame.jpg` — browsers and test tools
- **virtual USB UVC gadget** (`2bd9:ba60`) — the `lsusb` / uvcvideo path, see
  [docs/virtual-uvc-gadget.md](docs/virtual-uvc-gadget.md)

Session ownership is enforced by a flock lease (`/run/huddly-h3ba/rtsp.lock`) and
reconnect pacing is shared state (`/run/huddly-h3ba/session.json`) so no tool can
drive the camera into its reconnect "grudge" state. Unplug → idle; replug → reconnects.

Check status anytime:

```bash
systemctl status h3ba-relay        # is the relay running?
journalctl -u h3ba-relay -f        # live logs
curl -s http://127.0.0.1:8766/status.json   # MJPEG relay health
v4l2-ctl --list-devices            # "Huddly L1" present?
```

### Relay health and tuning

`/status.json` reports the drain `fps`, `last_frame_age_s` (seconds since the
last accepted frame), `identical_frames` (consecutive byte-identical frames),
`session_uptime_s`, and whether the loopback mirror is alive. If fps sits well
below the camera rate the relay is falling behind and the camera starts
replaying its internal buffer; the burned-in clock jumps minutes behind when
that happens. Acceptance checks:

```bash
./tests/relay-fps-check.py                            # 15s window, >= 20 fps
./tests/relay-fps-check.py --seconds 60 --min-fps 25  # longer soak
python3 -m unittest discover tests                    # unit suites
```

`h3ba-relay` reads these environment variables (set them in
`/etc/systemd/system/h3ba-relay.service`, then `systemctl daemon-reload &&
systemctl restart h3ba-relay`):

| Variable | Default | Effect |
|---|---|---|
| `H3BA_JPEG_Q` | `3` | MJPEG quality (ffmpeg `-q:v`, lower is better). Feeds both the HTTP stream and the loopback mirror. |
| `H3BA_STALL_TIMEOUT` | `8` | Seconds without any MJPEG data before the session restarts. |
| `H3BA_FREEZE_FRAMES` | `90` | Consecutive byte-identical frames (~3s) before a frozen session is restarted. |
| `H3BA_BURN_TIME` | `0` | Set to `1` to burn the wallclock into every frame (latency debugging). |
| `H3BA_WIDTH` / `H3BA_HEIGHT` / `H3BA_FPS` | `1920` / `1080` / `30` | Output format (camera max is 1080p30). |

### Virtual camera stack

The relay writes to a **v4l2loopback** device named "Huddly L1". PipeWire serves
multiple desktop apps simultaneously from that single device node — the same
experience as a real USB webcam.

```bash
# v4l2loopback options (e.g. /etc/modprobe.d/v4l2loopback.conf):
# options v4l2loopback video_nr=10 card_label="Huddly L1" exclusive_caps=1
sudo modprobe v4l2loopback video_nr=10 card_label="Huddly L1" exclusive_caps=1
```

### Secure Boot (one-time MOK enrollment)

With Secure Boot enabled, a DKMS-built module loads only if its signing key is enrolled:

```bash
sudo mokutil --import /var/lib/dkms/mok.pub       # pick a one-time password
sudo reboot                                       # choose "Enroll MOK" at boot
```

Until enrollment completes, `modprobe v4l2loopback` fails with
*"Key was rejected by service"* and the relay cannot write to `/dev/video10`.

### Known pitfall: Cheese remembers the wrong camera

Cheese persists its selected camera in GSettings. With an H3SA also plugged in, it may
remember the empty adapter (`USB Adapter (V4L2)`) and show black forever. Reset with:

```bash
gsettings set org.gnome.Cheese camera 'Huddly L1 (V4L2)'
```

If both adapters are plugged in and Cheese still misbehaves, unplug the H3SA.

### Known pitfall: camera invisible until desktop device monitors rescan

`v4l2loopback` loads at boot (via `modules-load.d`) **before any producer
exists**, so with `exclusive_caps=1` udev snapshots
`ID_V4L_CAPABILITIES=:video_output:` and PipeWire's V4L2 monitor scans an
output-only node. When the relay later flips caps to capture, nothing rescans:
GStreamer-based apps delegate their device list to PipeWire, so Cheese/browsers
never see "Huddly L1" even though direct openers (ffmpeg, anything reading
/dev/video10 itself) work fine. `h3ba-relay-supervisor.py` fires a udev change
event and restarts the user session's PipeWire only when the loopback has no
consumer yet (`notify_desktop`) — restarting it unconditionally on every
pipeline restart tears down active camera clients and was itself the cause of
a permanent freeze loop.

The loopback node also permits a **single reader**: a second consumer opening
`/dev/video10` while one is streaming gets `EBUSY`. Once a portal app activates
the camera, the PipeWire daemon itself holds the node open and serves frames to
clients through it — that is normal. Close direct readers (`ffplay`, `ffmpeg`,
`gst-launch`) before probing the device with another tool, and prefer launching
the GUI app you actually want to watch through.

Browser view without opening a second RTSP session:

```bash
./tests/rtsp-browser-view.py          # consumer mode (relay must be running)
./tests/rtsp-browser-view.py --standalone   # direct RTSP (stop relay first)
```

### Known pitfall: torn picture after changing the relay resolution

PipeWire caches the V4L2 node's advertised format. If the producer (the mirror
ffmpeg) switches size while the desktop keeps its old view, apps capture with
stale geometry: 1080p YUYV frames read as 1280x720 come out sheared and
visually doubled at a healthy 30fps — broken picture, fine frame rate. The
scan order matters too: a monitor scan that runs *before* the mirror applies
the new format caches the previous size.

`h3ba-relay-supervisor.py` remembers the format it last advertised
(`/run/huddly-h3ba/loopback-format`) and forces a `notify_desktop()` rescan
when `H3BA_WIDTH`/`H3BA_HEIGHT` change, even while a client is streaming. If
you still end up with a torn picture, repair it in this order:

```bash
# close the camera app, then:
sudo systemctl restart h3ba-relay            # mirror re-applies the new format
sleep 5                                      # wait for the mirror to be streaming
systemctl --user restart pipewire wireplumber # enumeration now sees the new size
# reopen the camera app
```

### Known pitfall: camera drops RTSP sessions that reconnect too fast

The camera's RTSP server (gst-rtsp-server) serves a single session and
punishes rapid reconnection: a session opened seconds after the previous one
ended dies within ~3s, while a session opened after a sufficient idle period
streams indefinitely. A fixed reconnect cadence therefore produces an endless
few-seconds-live / minute-frozen loop that looks exactly like a static image
in Cheese.

`h3ba-relay-supervisor.py` measures each session's data lifetime and
escalates its reconnect wait (30s → 120s → 480s → 600s cap) until a session
sticks; a healthy run resets to immediate retries. Shared state in
`/run/huddly-h3ba/session.json` ensures all tools respect the same ladder.
An 8s no-data watchdog restarts the first stall immediately without entering
the ladder; only if the fresh session stalls again does the cooldown apply.
A 60s no-acceptable-frames bound covers corrupt-stream cases without
churning sessions over a dark scene. Because a dead RTSP session and the
camera wedge both make ffmpeg re-emit the exact same frame (the counter
stays high), the reader also tracks byte-identical frames: a streak of
`H3BA_FREEZE_FRAMES` (default 90, ~3s) restarts the session, and if a fresh
session is still frozen the logs point at the gRPC `Reset` (port 50051) or
a power cycle.

After heavy hammering the camera's grudge deepens: 90s idle bought only
dead-on-arrival sessions, while ~11 minutes of complete silence healed it.
The 600s cap covers that. If the feed is wedged and you don't want to wait
out the ladder, `sudo systemctl stop h3ba-relay`, leave the camera alone for
10+ minutes, then start it again — or power-cycle the camera (unplug the
H3BA from USB; the camera's PoE dies with it).

To prove the feed is live rather than a stuck frame, tap the same PipeWire
node Cheese reads and check that frames keep arriving:

```bash
pw-dump | grep -m1 video10     # note the node id
gst-launch-1.0 -q pipewiresrc target-object=<id> ! videoconvert \
  ! video/x-raw,format=YUY2 ! multifilesink location=/tmp/now.raw
# stat -c '%Y' /tmp/now.raw keeps advancing => live; frozen mtime => stalled
```

## Verify

```bash
ls /sys/bus/usb/drivers/lan78xx/     # should list <bus>-<port>:1.0
ip -br link | grep -E 'huddly|enx'   # interface UP, LOWER_UP when camera connected
python3 tools/h3ba_discover.py       # prints camera IP, e.g. 169.254.73.50
v4l2-ctl --list-devices              # "Huddly L1" once loopback relay runs
```

Once the L1/S1 is connected to the H3BA via Ethernet and powered:

- **WS-Discovery** UDP/3702 — find camera
- **RTSP** TCP/554 — `rtsp://<camera-ip>:554/main-video?width=1280&height=720` — the **only** video transport
- **gRPC** TCP/50051 — [Huddly SDK](https://developer.huddly.com/) — control plane only (formats, settings, PTZ, analytics). `GetVideoFormats` itself returns RTSP URLs, and no RPC streams video on this camera: Huddly's own SDK (`IpBaseDevice`) has no gRPC video path, and `GetRawBuffer` — the only `Chunk`-streaming RPC — produces nothing on the L1.

## Virtual USB UVC gadget (`2bd9:ba60` in `lsusb`)

On top of the relay, a second stack makes the camera appear in `lsusb` as a USB
Video Class device: a custom **bulk-streaming UVC gadget function**
(`usb_f_uvcbulk`, DKMS) served over the kernel's virtual host controller
(`dummy_hcd`), fed from the relay's MJPEG stream.

The installer enables the gadget service by default, so camera pickers list
both this USB webcam and the relay's loopback camera under the same
"Huddly L1" name. If you only want one entry:

```bash
sudo systemctl disable --now huddly-uvc-gadget   # keep only the relay camera
sudo systemctl enable --now huddly-uvc-gadget    # bring the USB surface back
```

```bash
systemctl status huddly-uvc-gadget      # gadget setup + feeder
lsusb | grep ba60                       # 2bd9:ba60 Huddly L1 (H3BA virtual UVC)
v4l2-ctl --list-devices                 # extra "dummy_udc" capture device
journalctl -u huddly-uvc-gadget -f
```

Why this needs custom kernel work: `dummy_hcd` cannot emulate isochronous
transfers, and the stock `usb_f_uvc` only creates isochronous endpoints, so a
bulk variant of the gadget function is required (UVC itself allows bulk
streaming — real bulk cameras like the H3SA use it). The device is
**local-only** — `dummy_hcd` is a loopback; nothing is electrically present on
a USB port. Full details, pitfalls, and maintenance notes:
[docs/virtual-uvc-gadget.md](docs/virtual-uvc-gadget.md).

For a real USB webcam in `lsusb` on another machine, use an **H3SA**
(`2bd9:ba01`).

## H3SA (USB adapter) — no driver needed

If you use the **H3SA** instead of the H3BA, the camera appears as standard UVC:

```bash
ls /dev/video*    # e.g. /dev/video0, /dev/video1
```

Works with any V4L2 app (OBS, Cheese, Firefox, etc.). An H3SA with nothing attached
still enumerates as an empty UVC capture device — that's the black-camera source.

## Manual one-shot bind

```bash
sudo modprobe lan78xx
echo 2bd9 ba5e | sudo tee /sys/bus/usb/drivers/lan78xx/new_id
```

## Project layout

```
driver/
  bootstrap-h3ba.sh     # apt deps + install-h3ba.sh (recommended)
  install-h3ba.sh       # Install script
  h3ba-relay.service  # systemd unit (installed to /etc/systemd/system/)
  huddly-uvc-gadget.sh       # configfs setup for the virtual UVC gadget
  huddly-uvc-gadget.service  # systemd unit for the gadget + feeder
  uvc-bulk/                  # usb_f_uvcbulk DKMS sources (bulk UVC gadget)
    patches/                 # the actual kernel patch
  huddly-h3ba.conf    # modprobe.d snippet (lan78xx new_id)
  v4l2loopback-huddly.conf   # modprobe.d: video10 / Huddly L1
  huddly-v4l2loopback.conf   # modules-load.d
  99-huddly-h3ba.rules
  80-huddly-h3ba.network
  huddly-h3ba.nmconnection
  huddly_h3ba.c       # Legacy RE skeleton (superseded by lan78xx)
tools/
  h3ba-relay-supervisor.py  # Sole RTSP owner; ffmpeg -> v4l2 + MJPEG HTTP
  h3ba-uvc-gadget-feed.py   # Gadget-side app: MJPEG -> UVC gadget V4L2 node
  h3ba_frame.py             # JPEG frame quality checks (histogram-based)
  h3ba_session.py           # Shared session lease + reconnect cooldown
  h3ba_discover.py          # WS-Discovery client
  h3ba_stream.py            # gRPC GetVideoFormats -> RTSP URL
tests/
  rtsp-browser-view.py      # Browser viewer (relay consumer or --standalone)
  cam-sanity.py             # V4L2 device test
  relay-fps-check.py        # Acceptance: /status.json fps + frame counter
  test_frame_quality.py     # Unit tests: quality verdicts, parity, speed
  test_h3ba_session.py      # Unit tests: reconnect ladder
docs/protocol-notes.md
docs/virtual-uvc-gadget.md
```

## Upstream kernel patch (optional)

To avoid `new_id`, add to `drivers/net/usb/lan78xx.c` in the kernel tree:

```c
{ USB_DEVICE(0x2bd9, 0xba5e) },  /* Huddly H3BA USB to PoE Adapter */
```

## References

- [Huddly developer docs](https://developer.huddly.com/)
- [Huddly Camera Service MSI](https://huddlyreleaseserver.azurewebsites.net/download/stable/hcs-core-win-x64) (contains LAN7800 driver)
- Linux `Documentation/networking/device_drivers/ethernet/microchip/lan78xx.rst`
