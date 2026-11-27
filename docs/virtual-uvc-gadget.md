# Virtual USB UVC gadget (bulk streaming over dummy_hcd)

## Goal

Make the H3BA camera appear in `lsusb` as a USB Video Class device bound to
`uvcvideo`, in addition to the existing v4l2loopback "Huddly L1" path:

```
H3BA (LAN7800) ──► lan78xx ──► RTSP ──► h3ba-relay ──► /stream.mjpg ──┐
                                                                      ▼
apps ──► uvcvideo ──► dummy_hcd (virtual host) ──► usb_f_uvcbulk ──┘
```

## Why stock kernels can't do this

1. **`dummy_hcd` does not emulate isochronous USB transfers.**
2. **Stock `usb_f_uvc` only creates isochronous streaming endpoints.** Binding
   to `dummy_udc.0` fails with `Unable to allocate streaming EP` / `-EINVAL`.
3. UVC *does* allow bulk streaming endpoints (real bulk cameras like the H3SA
   use them); only the in-kernel gadget function lacks support, and the old
   unmerged bulk patches don't apply to 6.12.

## The solution: `usb_f_uvcbulk` (DKMS)

`driver/uvc-bulk/` contains a vendored copy of the 6.12 UVC gadget function
patched for bulk streaming, registered as configfs function **`uvcbulk`**
(see its README). It builds out-of-tree via DKMS (`huddly-uvcbulk/0.1`),
installs to `/lib/modules/$(uname -r)/updates/dkms/`, and auto-rebuilds on
kernel upgrades.

Setup (`driver/huddly-uvc-gadget.sh`, idempotent):

- loads `configfs`, `libcomposite`, `dummy_hcd`, `uvcvideo`, `usb_f_uvcbulk`
- creates gadget `huddly-virtual`: VID `2bd9` PID `ba60`, YUY2 + MJPEG
  1280x720@30 (override with `H3BA_WIDTH/HEIGHT/FPS`), UVC control + streaming
  headers, `streaming_bulk=1`, binds `dummy_udc.0`

The function binds **deactivated**: the USB pullup stays down and the device
does not enumerate yet. That happens when the gadget-side app starts.

## The gadget-side app: `huddly-uvc-feed` (Rust; formerly `h3ba-uvc-gadget-feed.py`)

The UVC gadget V4L2 node (`/dev/video*` with driver `g_uvc`) is a *video
output* device with the standard UVC gadget contract:

1. `S_FMT(MJPEG)` → `REQBUFS` → mmap → `QBUF` all → `STREAMON`
   (bulk streaming is app-driven; the endpoint was already enabled by
   SET_CONFIGURATION),
2. subscribe to `UVC_EVENT_*` — subscribing to `UVC_EVENT_SETUP` flips the
   pullup (`uvc_function_connect`), so the device enumerates **here**,
3. answer probe/commit control requests (`UVC_EVENT_SETUP`/`UVC_EVENT_DATA`)
   via `UVCIOC_SEND_RESPONSE` — UVC 1.10 wants 34-byte streaming controls,
   format index 2 = MJPEG in our descriptor layout,
4. `DQBUF` → copy the newest relay frame → `QBUF`, **paced to one buffer per
   frame slot**. Each cycle hands the host exactly one UVC frame, so the
   refill rate *is* the frame rate; an unpaced loop re-sends the same cached
   frame at wire speed (thousands of duplicate fps). Idle periods with no
   host reader are normal — `sent` stays flat and `inflight` stays at the
   buffer count until an app opens the device.

The video source is the relay's MJPEG stream
(`http://127.0.0.1:8766/stream.mjpg`) — a downstream consumer that never
touches the camera's single RTSP session.

## Verification

```bash
lsusb | grep ba60                # 2bd9:ba60 Huddly L1 (H3BA virtual UVC)
v4l2-ctl --list-devices          # new "dummy_udc" capture device
sudo journalctl -u huddly-uvc-gadget -f
v4l2-ctl -d /dev/videoN --stream-mmap --stream-count=5   # host-side smoke test
```

## Known pitfalls

- **Feeder must be running for the device to exist.** Without it the gadget is
  bound but deactivated — `lsusb` shows nothing. `huddly-uvc-gadget.service`
  keeps it alive (`Restart=on-failure`).
- **Don't open the gadget node with random tools** (cam-gtk, ffplay). The node
  speaks the UVC gadget event protocol; a naive writer can wedge the module
  instance so badly that only a reboot clears it (D-state tasks stuck in
  `uvc_v4l2_release` block unbind and `rmmod`).
- A stale `/dev/video*` from a just-torn-down gadget instance can return
  `ENOTTY` right after re-creation; the feeder retries and picks the correct
  node by driver name (`g_uvc`).
- Secure Boot: DKMS-built modules need the MOK enrolled (see README), same as
  v4l2loopback.

## What this is not

The virtual camera is **local only** — `dummy_hcd` is a loopback inside this
kernel; the USB device is not electrically present on any port. Other
machines still need the network/RTSP path or a real H3SA.
