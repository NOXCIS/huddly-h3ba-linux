# Huddly Windows stack — RE findings (IDA Pro 9.4)

Reverse-engineered from the Huddly Camera Service MSI v9.1.2
(`msi-extract/`, downloaded as `hcs-core-win-x64.zip`) with headless IDA 9.4.
Binaries live in `re/binaries/`, raw dumps in `re/out/`. Re-run anytime with:

```bash
cd re && .venv/bin/python ida_analyze.py binaries/<file> out/<name>
```

## Verified architecture (Windows)

```
+----------------------------------------------------------+
| HuddlyCameraService.exe  (.NET 8 self-contained, 129 MB) |
|   - github.com/Huddly/sdk-dotnet, gRPC :50051, RTSP :554 |
|   - P/Invokes the native shim below                      |
+---------------------------+------------------------------+
                            |
                +-----------v-----------+
                | HuddlyService.dll     |   exports:
                | (native, 142 KB)      |   IPDRV_PushFrame
                | thin DeviceIoControl  |   IPDRV_SetProperty
                | wrappers ("IPDRV")    |   IPDRV_SetState
                +-----------+-----------+   IPDRV_XU_Reply
                            |               IPDRV_WaitForEvent
                +-----------v-----------+
                | huddlyipcam.sys       |   AVStream/KS miniport
                | KSCATEGORY_VIDEO_CAMERA
                | pin: PINNAME_VIDEO_CAPTURE, MJPG
                +-----------+-----------+
                            |
              Windows Frame Server / Media Foundation
              (Teams, Zoom, Camera app see a normal camera)

HuddlySystemService.exe: separate lifecycle manager; creates the
\\.\SWD# device node from "huddlyipcam.inf", watches
`sc query HuddlyIpCam`, exposes \\.\pipe\huddly_system.
```

**Verdict for our Linux port:** this is exactly the architecture we built
independently (relay pulls RTSP/MJPEG from the camera and feeds a virtual
camera device). Huddly's own Windows driver is *also* a userspace-fed virtual
camera with an MJPEG payload — our relay + v4l2loopback + bulk-UVC-gadget
stack is architecturally faithful, and MJPEG end-to-end is confirmed (the
driver has no H.264/YUY2 data ranges at all).

## IOCTL interface (FILE_DEVICE_UNKNOWN = 0x22, METHOD_BUFFERED)

Dispatch table at `huddlyipcam.sys+0x14970`; vendor function codes 0x800+.

| IOCTL      | Export (caller)      | Kernel handler                    | Buffer |
|------------|----------------------|-----------------------------------|--------|
| `0x22E000` | `IPDRV_PushFrame`    | `CCameraDevice::onIoctlReceiveFrame` | IN, `frame[3] + 16` |
| `0x22E008` | (debug)              | `CCameraDevice::onIoctlDebug`     | IN |
| `0x22E00C` | `IPDRV_WaitForEvent` | `CCameraDevice::onIoctlEvent`     | OUT, `0x42C` (blocking) |
| `0x22E010` | `IPDRV_SetProperty`  | `CCameraDevice::onIoctlSetProperty` | IN, `{u32, s32}` |
| `0x22E014` | `IPDRV_SetState`     | `CCameraDevice::onIoctlSetState`  | IN, 16 bytes |
| `0x22E018` | `IPDRV_XU_Reply`     | `CCameraDevice::onIoctlXUReply`   | IN, `0x30` bytes |

```c
/* HUDDLY_IOCTL_FRAME (0x22E000) input — verified on both sides:
   DLL: DeviceIoControl(h, 0x22E000, f, f[3] + 16, 0, 0, 0, 0)
   KERN: rejects len != f[3]+16 ("Receive frame: wrong size"),
         rejects f[1]/f[2] != negotiated w/h ("got wrong resolution") */
struct huddly_frame {
    uint32_t pts;      /* presentation timestamp */
    uint32_t width;    /* must equal negotiated width  */
    uint32_t height;   /* must equal negotiated height */
    uint32_t size;     /* payload bytes */
    /* uint8_t mjpeg[size]; */
};

/* HUDDLY_IOCTL_SET_PROPERTY (0x22E010) input */
struct huddly_property { uint32_t type; int32_t value; };
/*  type 0 = Pan  (-180..180), 1 = Tilt (-180..180), 2 = Zoom (0..255)
    (mirrors KSPROPERTY_CAMERACONTROL_PAN/TILT/ZOOM) */

/* HUDDLY_IOCTL_SET_STATE (0x22E014) input: 16 bytes, 4 dwords
   (width, height, ?, state) — on enable the driver calls
   KsFilterFactorySetDeviceClassesState(factory, 1): camera goes live */

/* HUDDLY_IOCTL_EVENT (0x22E00C): blocking pull, 0x42C-byte out struct.
   Service wakes when an app issues a KS/XU control; answers camera
   control via gRPC, then replies through HUDDLY_IOCTL_XU_REPLY (0x30
   bytes) — a full USB Extension Unit proxy (UVC XU GET/SET). */
```

## KS pin formats (from KS_DATARANGE_VIDEO in .rdata)

- Media: `KSDATAFORMAT_TYPE_VIDEO` / `KSDATAFORMAT_SUBTYPE_MJPG` /
  `KSDATAFORMAT_SPECIFIER_VIDEOINFO` — **MJPG only**
- Advertised sizes: **1920×1080** (biSizeImage 6222848) and **1280×720**
  (biSizeImage 2764800), 24 bpp; a 640×360 rect also appears in the ranges
- Registration: `IoRegisterDeviceInterface(KSCATEGORY_VIDEO_CAMERA)` +
  `KSCATEGORY_CAPTURE`; pin named `PINNAME_VIDEO_CAPTURE`
- PTZ handlers validate `KSPROPERTY_CAMERACONTROL_S` and
  `KSCAMERA_EXTENDEDPROP_VIDEOPROCSETTING_W_HEADER` (extended zoom)

## Per-binary notes

| Binary | Type | IDA verdict |
|--------|------|-------------|
| `HuddlyCameraService.exe` (129 MB) | .NET 8 single-file (ASP.NET Core, gRPC, sdk-dotnet) | **IDA is the wrong tool** — managed IL. Use ILSpy/`ilspycmd`, or read the open-source [Huddly/sdk-dotnet](https://github.com/Huddly/sdk-dotnet) |
| `HuddlyService.dll` (142 KB) | native x64 | IOCTL shim; exported `IPDRV_*` names recovered — fully mapped |
| `huddlyipcam.sys` (113 KB) | native KS miniport | 91 functions, all decompiled — fully mapped (above) |
| `HuddlySystemService.exe` (1.4 MB) | native x64 | SWD device-node installer/monitor for the driver, pipe `\\.\pipe\huddly_system` |
| `DriverTest.exe` (480 KB) | native x64 | WHQL-style integrity test; no IOCTL calls — not interesting |
| `lan7800.sys` (147 KB) | native NDIS | stock Microchip LAN7800 driver — already understood, skip |

## Method / re-running

- `re/ida_analyze.py` — headless idalib pipeline: imports, strings,
  functions, GUID scan (known KS GUIDs labeled), Hex-Rays decompile of up to
  N functions into `out/<name>/decomp/`
- `re/ida_ioctl_table.py`, `re/ida_dataranges.py`, `re/ida_ranges3.py` —
  one-off table/struct decoders (keep for future firmware/driver targets)
- IDA 9.4 lives in `~/ida-pro-9.4`; idalib venv is `re/.venv`
  (`idapro` wheel activated against the install dir)
- GUI: `~/ida-pro-9.4/ida` for interactive sessions — the `.i64` from
  headless runs can be opened directly

## XU / control proxy (kernel side, from the decompilation)

`huddlyipcam.sys` embeds exactly two Extension-Unit GUIDs (file offsets
0x14310 / 0x14360) — the same two Huddly publishes in
[github.com/Huddly/XU-API](https://github.com/Huddly/XU-API):

| Feature | XU GUID | selectors | len | op |
|---|---|---|---|---|
| autozoom available | `f6acc829-acdb-e511-8424-f39068f75511` | 0x09 | 1 | GET |
| autozoom on/off | `f6acc829-acdb-e511-8424-f39068f75511` | 0x0a | 1 | GET/SET |
| framing mode (normal/gallery/dup) | `f6acc829-acdb-e511-8424-f39068f75511` | 0x0b | 1 | GET/SET |
| software version (`[3].[2].[1]`) | `f6acc829-acdb-e511-8424-f39068f75511` | 0x13 | 8 | GET |
| genius framing | `a8bd5df2-1a98-474e-8dd0-d92672d194fa` | 0x02 | 1 | GET/SET |
| people count control | `a8bd5df2-1a98-474e-8dd0-d92672d194fa` | 0x07 | 1 | GET/SET |
| people count reading | `a8bd5df2-1a98-474e-8dd0-d92672d194fa` | 0x08 | 1 | GET |

The proxy flow: an app's KS/UVC XU request is parked by the driver and
delivered to the service as a ≤0x42C-byte event (`onIoctlEvent`, blocking
pull with 300 s timeout); the service answers gRPC-style with
`onIoctlXUReply`: 48-byte `{u64 request_id; u32 len ≤ 32; payload[≤32]}`,
matched by id to the parked request. `IPDRV_SetProperty` carries
Pan/Tilt/Zoom (types 0/1/2, ±180 / 0..255) — the PTZ surface.

(A third GUID `d38cc827-e34f-4453-9df4-1e796e9f1d07` appears only in the
.NET service (`SoftCamera.VideoOutput_XuReceive`) — an internal
virtual-camera XU, not part of the USB surface.)

## XU/PTZ parity in our virtual UVC gadget (implemented)

`driver/huddly-uvc-gadget.sh` now creates both Huddly XUs via configfs
(`control/extensions/`, unit IDs 4 and 5 by creation order) and
`tools/h3ba-uvc-gadget-feed.py` answers their GET/SET from a local cache
(values per the XU-API table; fw version reports 1.6.5 like the real
device). The camera terminal advertises **zoom absolute** so apps get a
real `V4L2_CID_ZOOM_ABSOLUTE` (0..100, step 1). A follow-up could forward
SET_CUR to the camera via the relay's gRPC session; today values persist
locally so XU-API-style tools enumerate and operate cleanly.

Verification: `sudo python3 tests/virtual-xu-check.py /dev/videoN` (host
side, via uvcvideo `UVCIOC_CTRL_QUERY`) — 11/11 checks pass, plus
`v4l2-ctl --set-ctrl zoom_absolute=42` round-trips.

Three hard-won configfs gotchas, for posterity:

1. Attribute names are **camelCase** (`bmControls`, `guidExtensionCode`,
   `baSourceID`, `bNumControls`) — a wrong name + shell `>` (O_CREAT)
   surfaces as `Permission denied` (configfs has no `create` op).
2. configfs runs the store handler **per write()**; bash's printf/echo
   builtins split at every `\n`, so multi-line values must be written in
   ONE syscall — use `/usr/bin/printf`.
3. uvcvideo reads terminal **and** XU `bmControls` as ONE BIT per selector
   (not the UVC spec's 2-bit pairs), with a *compact* numbering for camera
   terminals that skips reserved selectors (bit 9 = zoom absolute, bit 10 =
   zoom relative — verified empirically).

## Open questions / next steps

1. `0x42C`-byte event struct field layout (only size verified so far).
2. Forward gadget XU/zoom SET_CUR to the camera through the relay's gRPC
   session (`IIpDevice.SetXu(Guid, control, payload)` / pan-tilt-zoom).
3. ILSpy pass over `HuddlyCameraService.exe` if we ever need the service's
   XU-to-gRPC mapping table (which selector maps to which camera feature).
