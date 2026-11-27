#!/usr/bin/env python3
"""h3ba-uvc-gadget-feed.py — feed the virtual Huddly UVC gadget from h3ba-relay.

This is the userspace half of the bulk-UVC gadget (usb_f_uvcbulk, see
driver/uvc-bulk/). The gadget's V4L2 side is an *output* device driven by the
standard UVC gadget contract:

  1. open the g_uvc node, S_FMT(MJPEG), REQBUFS, mmap, QBUF all, STREAMON
     (for bulk endpoints streaming is app-driven: STREAMON starts the pump;
     the endpoint itself was already enabled by SET_CONFIGURATION),
  2. subscribe to UVC events — subscribing to UVC_EVENT_SETUP flips the
     gadget pullup (uvc_function_connect), which makes dummy_hcd enumerate
     the device so uvcvideo binds it on the host side,
  3. answer UVC_EVENT_SETUP / UVC_EVENT_DATA control requests
     (probe/commit negotiation) via UVCIOC_SEND_RESPONSE,
  4. DQBUF -> copy the latest relay frame -> QBUF, forever.

Video source: h3ba-relay's MJPEG endpoint (default
http://127.0.0.1:8766/stream.mjpg). Reading from the relay is a downstream
consumer — it never touches the camera's single RTSP session.

Result: `2bd9:ba60 Huddly L1 (H3BA virtual UVC)` in lsusb, served to any
V4L2/PipeWire app through the stock uvcvideo driver.
"""

import argparse
import ctypes
import errno
import fcntl
import glob
import os
import select
import signal
import struct
import sys
import threading
import time
import urllib.request

# --------------------------------------------------------------------------
# Linux ABI bits (x86_64, matching /usr/include/linux)
# --------------------------------------------------------------------------

_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = 8
_IOC_SIZESHIFT = 16
_IOC_DIRSHIFT = 30
_IOC_NONE, _IOC_WRITE, _IOC_READ = 0, 1, 2


def _ioc(dir_, type_, nr, size):
    return (dir_ << _IOC_DIRSHIFT) | (ord(type_) << _IOC_TYPESHIFT) | (nr << _IOC_NRSHIFT) | (size << _IOC_SIZESHIFT)


def _IOWR(t, n, s):
    return _ioc(_IOC_READ | _IOC_WRITE, t, n, ctypes.sizeof(s))


def _IOW(t, n, s):
    return _ioc(_IOC_WRITE, t, n, ctypes.sizeof(s))


def _IOR(t, n, s):
    return _ioc(_IOC_READ, t, n, ctypes.sizeof(s))


class v4l2_capability(ctypes.Structure):
    _fields_ = [("driver", ctypes.c_uint8 * 16),
                ("card", ctypes.c_uint8 * 32),
                ("bus_info", ctypes.c_uint8 * 32),
                ("version", ctypes.c_uint32),
                ("capabilities", ctypes.c_uint32),
                ("device_caps", ctypes.c_uint32),
                ("reserved", ctypes.c_uint32 * 3)]


class v4l2_pix_format(ctypes.Structure):
    _fields_ = [("width", ctypes.c_uint32),
                ("height", ctypes.c_uint32),
                ("pixelformat", ctypes.c_uint32),
                ("field", ctypes.c_uint32),
                ("bytesperline", ctypes.c_uint32),
                ("sizeimage", ctypes.c_uint32),
                ("colorspace", ctypes.c_uint32),
                ("priv", ctypes.c_uint32),
                ("flags", ctypes.c_uint32),
                ("ycbcr_enc", ctypes.c_uint32),
                ("quantization", ctypes.c_uint32),
                ("xfer_func", ctypes.c_uint32)]


class v4l2_format(ctypes.Structure):
    class _fmt(ctypes.Union):
        _fields_ = [("pix", v4l2_pix_format),
                    ("raw", ctypes.c_uint8 * 200),
                    # kernel union holds pointer-bearing structs (v4l2_window),
                    # so it is 8-byte aligned: offsetof(fmt)==8, sizeof==208.
                    # V4L2 ioctl numbers encode the size and 6.12.10x kernels
                    # reject mismatches with ENOTTY.
                    ("_align", ctypes.c_uint64)]
    _fields_ = [("type", ctypes.c_uint32),
                ("fmt", _fmt)]


class v4l2_requestbuffers(ctypes.Structure):
    _fields_ = [("count", ctypes.c_uint32),
                ("type", ctypes.c_uint32),
                ("memory", ctypes.c_uint32),
                ("capabilities", ctypes.c_uint32),
                ("flags", ctypes.c_uint8),
                ("reserved", ctypes.c_uint8 * 3)]


class v4l2_timecode(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32),
                ("flags", ctypes.c_uint32),
                ("frames", ctypes.c_uint8),
                ("seconds", ctypes.c_uint8),
                ("minutes", ctypes.c_uint8),
                ("hours", ctypes.c_uint8),
                ("userbits", ctypes.c_uint8 * 4)]


class v4l2_buffer(ctypes.Structure):
    _fields_ = [("index", ctypes.c_uint32),
                ("type", ctypes.c_uint32),
                ("bytesused", ctypes.c_uint32),
                ("flags", ctypes.c_uint32),
                ("field", ctypes.c_uint32),
                ("timestamp", ctypes.c_int64 * 2),
                ("timecode", v4l2_timecode),
                ("sequence", ctypes.c_uint32),
                ("memory", ctypes.c_uint32),
                ("m", ctypes.c_uint64),          # union, 8 bytes on 64-bit
                ("length", ctypes.c_uint32),
                ("reserved2", ctypes.c_uint32),
                ("request_fd", ctypes.c_int32)]


class v4l2_event(ctypes.Structure):
    # NOTE: the u union is 8-byte aligned in the kernel ABI (v4l2_event_ctrl
    # contains an __s64), so there are 4 bytes of padding after type. Without
    # it every request read out of u is shifted by 4 bytes.
    _fields_ = [("type", ctypes.c_uint32),
                ("_u_pad", ctypes.c_uint32),
                ("u", ctypes.c_uint8 * 64),
                ("pending", ctypes.c_uint32),
                ("sequence", ctypes.c_uint32),
                ("timestamp", ctypes.c_int64 * 2),
                ("id", ctypes.c_uint32),
                ("reserved", ctypes.c_uint32 * 8)]


class v4l2_event_subscription(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32),
                ("id", ctypes.c_uint32),
                ("flags", ctypes.c_uint32),
                ("reserved", ctypes.c_uint32 * 5)]


class v4l2_fmtdesc(ctypes.Structure):
    _fields_ = [("index", ctypes.c_uint32),
                ("type", ctypes.c_uint32),
                ("flags", ctypes.c_uint32),
                ("description", ctypes.c_uint8 * 32),
                ("pixelformat", ctypes.c_uint32),
                ("mbus_code", ctypes.c_uint32),
                ("reserved", ctypes.c_uint32 * 3)]


class usb_ctrlrequest(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("bRequestType", ctypes.c_uint8),
                ("bRequest", ctypes.c_uint8),
                ("wValue", ctypes.c_uint16),
                ("wIndex", ctypes.c_uint16),
                ("wLength", ctypes.c_uint16)]


class uvc_request_data(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("length", ctypes.c_int32),
                ("data", ctypes.c_uint8 * 60)]


VIDIOC_QUERYCAP = _IOR('V', 0, v4l2_capability)
VIDIOC_ENUM_FMT = _IOWR('V', 2, v4l2_fmtdesc)
VIDIOC_G_FMT = _IOWR('V', 4, v4l2_format)
VIDIOC_S_FMT = _IOWR('V', 5, v4l2_format)
VIDIOC_REQBUFS = _IOWR('V', 8, v4l2_requestbuffers)
VIDIOC_QUERYBUF = _IOWR('V', 9, v4l2_buffer)
VIDIOC_QBUF = _IOWR('V', 15, v4l2_buffer)
VIDIOC_DQBUF = _IOWR('V', 17, v4l2_buffer)
VIDIOC_STREAMON = _IOW('V', 18, ctypes.c_int)
VIDIOC_STREAMOFF = _IOW('V', 19, ctypes.c_int)
VIDIOC_DQEVENT = _IOR('V', 89, v4l2_event)
VIDIOC_SUBSCRIBE_EVENT = _IOW('V', 90, v4l2_event_subscription)
UVCIOC_SEND_RESPONSE = _IOW('U', 1, uvc_request_data)

V4L2_BUF_TYPE_VIDEO_OUTPUT = 2
V4L2_MEMORY_MMAP = 1
V4L2_PIX_FMT_MJPEG = 0x47504A4D  # 'MJPG'

V4L2_EVENT_PRIVATE_START = 0x08000000
UVC_EVENT_CONNECT = V4L2_EVENT_PRIVATE_START + 0
UVC_EVENT_DISCONNECT = V4L2_EVENT_PRIVATE_START + 1
UVC_EVENT_STREAMON = V4L2_EVENT_PRIVATE_START + 2
UVC_EVENT_STREAMOFF = V4L2_EVENT_PRIVATE_START + 3
UVC_EVENT_SETUP = V4L2_EVENT_PRIVATE_START + 4
UVC_EVENT_DATA = V4L2_EVENT_PRIVATE_START + 5

USB_TYPE_CLASS = 0x20
USB_DIR_IN = 0x80

UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81
UVC_GET_MIN = 0x82
UVC_GET_MAX = 0x83
UVC_GET_RES = 0x84
UVC_GET_LEN = 0x85
UVC_GET_INFO = 0x86
UVC_GET_DEF = 0x87

UVC_VS_PROBE_CONTROL = 0x01
UVC_VS_COMMIT_CONTROL = 0x02

# The kernel rewrites wIndex so the streaming interface always reports as 1.
UVC_INTF_STREAMING = 1
UVC_INTF_CONTROL = 0

# VC unit IDs of the gadget descriptor: CT=1, PU=2, OT=3, then XUs in
# creation order (huddly-uvc-gadget.sh creates autozoom first, genius second).
UVC_UNIT_CT = 1
UVC_UNIT_XU_AUTOZOOM = 4  # f6acc829-acdb-e511-8424-f39068f75511
UVC_UNIT_XU_GENIUS = 5    # a8bd5df2-1a98-474e-8dd0-d92672d194fa

# Selector -> (length, get+set, default, max) per Huddly's public XU-API
# (github.com/Huddly/XU-API). Values are served from a local cache; a
# follow-up could forward SET_CUR to the camera via the relay's gRPC session.
XU_CONTROLS = {
    UVC_UNIT_XU_AUTOZOOM: {
        0x09: (1, False, b"\x01", b"\x01"),  # autozoom available (GET)
        0x0a: (1, True, b"\x00", b"\x01"),   # autozoom on/off
        0x0b: (1, True, b"\x00", b"\x02"),   # framing mode: normal/gallery/dup
        0x13: (8, False, bytes([0, 5, 6, 1, 0, 0, 0, 0]),  # sw version 1.6.5
               bytes(8)),
    },
    UVC_UNIT_XU_GENIUS: {
        0x02: (1, True, b"\x00", b"\x01"),   # genius framing on/off
        0x07: (1, True, b"\x00", b"\x02"),   # people count control
        0x08: (1, False, b"\x00", b"\xff"),  # people count reading
    },
}

# Camera terminal (unit 1) controls: what the bm_controls bitmap advertises.
CT_CONTROLS = {
    0x01: (1, True, b"\x00", b"\x00"),            # scanning mode
    0x0b: (2, True, b"\x00\x00", b"\x64\x00"),    # zoom absolute, max 100
}

# UVC 1.10 probe/commit payload: 34 bytes (uvcvideo uvc_video_ctrl_size()).
PROBE_SIZE = 34
JPEG_MAX = 1 << 20  # dwMaxVideoFrameBufferSize in the gadget descriptors


def pack_probe(fmt_index, frame_index, interval, max_frame, max_payload=262144):
    """Pack a UVC 1.1 streaming control (34 bytes, little-endian).

    Layout: bmHint(2) bFormatIndex(1) bFrameIndex(1) dwFrameInterval(4)
    wKeyFrameRate(2) wPFrameRate(2) wCompQuality(2) wCompWindowSize(2)
    wDelay(2) dwMaxVideoFrameSize(4) dwMaxPayloadTransferSize(4)
    dwClockFrequency(4) bmFramingInfo(1) bPreferedVersion(1)
    bMinVersion(1) bMaxVersion(1).

    dwMaxPayloadTransferSize sizes the host's bulk URBs (0 -> zero
    npackets -> STREAMON ENOMEM) and acts as the payload-split threshold
    in uvcvideo's bulk decoder: a payload longer than it is force-terminated
    mid-frame. It must therefore be >= the largest expected frame and is
    unrelated to the gadget's per-request bulk_req_size (16384).
    """
    return struct.pack(
        '<HBBIHHHHHIIIBBBB',
        0,              # bmHint
        fmt_index,      # bFormatIndex
        frame_index,    # bFrameIndex
        interval,       # dwFrameInterval (100 ns units)
        0, 0, 0, 0,     # wKeyFrameRate wPFrameRate wCompQuality wCompWindowSize
        0,              # wDelay
        max_frame,      # dwMaxVideoFrameSize
        max_payload,    # dwMaxPayloadTransferSize (payload-split threshold)
        0,              # dwClockFrequency
        0, 0, 0, 0,     # bmFramingInfo bPreferedVersion bMinVersion bMaxVersion
    )


# --------------------------------------------------------------------------
# relay MJPEG source
# --------------------------------------------------------------------------

class MjpegSource(threading.Thread):
    """Pulls JPEG frames out of an MJPEG multipart stream (marker scan)."""

    def __init__(self, url, log):
        super().__init__(daemon=True)
        self.url = url
        self.log = log
        self.lock = threading.Lock()
        self.frame = b""
        self.seq = 0
        self.stopflag = False

    def run(self):
        buf = b""
        backoff = 1
        connected = False
        while not self.stopflag:
            try:
                with urllib.request.urlopen(self.url, timeout=10) as r:
                    if not connected:
                        self.log("relay source connected")
                        connected = True
                    backoff = 1
                    while not self.stopflag:
                        chunk = r.read(65536)
                        if not chunk:
                            raise EOFError("relay closed stream")
                        buf += chunk
                        if len(buf) > 4 * JPEG_MAX:
                            buf = buf[-JPEG_MAX:]
                        self._scan(buf)
                        idx = buf.rfind(b"\xff\xd8\xff")
                        if idx > 0:
                            buf = buf[idx:]
            except Exception as exc:
                if connected:
                    self.log(f"relay source lost ({exc}); retrying")
                    connected = False
                time.sleep(backoff)
                backoff = min(backoff * 2, 15)

    def _scan(self, buf):
        """Extract complete JPEGs (SOI..EOI) from buf, keep the newest."""
        start = 0
        while True:
            soi = buf.find(b"\xff\xd8\xff", start)
            if soi < 0:
                return
            eoi = buf.find(b"\xff\xd9", soi + 3)
            if eoi < 0:
                return
            frame = buf[soi:eoi + 2]
            start = eoi + 2
            if len(frame) > JPEG_MAX:
                continue
            with self.lock:
                self.frame = frame
                self.seq += 1

    def latest(self):
        with self.lock:
            return self.frame, self.seq


# --------------------------------------------------------------------------
# gadget-side V4L2 + UVC event handling
# --------------------------------------------------------------------------

_LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
_LIBC.mmap.restype = ctypes.c_void_p
_LIBC.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]


class UvcGadget:
    def __init__(self, dev, args, log):
        self.fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
        self.args = args
        self.log = log
        self.bufs = []
        self.queued = 0
        self.streaming = False
        self.frames_sent = 0
        self.last_frame = b""
        self.source = None
        self.xu_cache = {}
        self.pending_vc_set = None
        cap = v4l2_capability()
        fcntl.ioctl(self.fd, VIDIOC_QUERYCAP, cap)
        self.driver = bytes(cap.driver).rstrip(b"\0").decode()
        self.bus = bytes(cap.bus_info).rstrip(b"\0").decode()

    def setup_stream(self):
        def step(msg):
            if self.args.verbose:
                self.log(msg)

        step("S_FMT")
        fmt = v4l2_format()
        fmt.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
        fmt.fmt.pix.width = self.args.width
        fmt.fmt.pix.height = self.args.height
        fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG
        fmt.fmt.pix.field = 1  # V4L2_FIELD_NONE
        fmt.fmt.pix.bytesperline = 0
        fmt.fmt.pix.sizeimage = JPEG_MAX
        fcntl.ioctl(self.fd, VIDIOC_S_FMT, fmt)
        p = fmt.fmt.pix
        if p.pixelformat != V4L2_PIX_FMT_MJPEG:
            raise RuntimeError("gadget refused MJPEG")
        self.log(f"format {p.width}x{p.height} MJPG sizeimage={p.sizeimage}")

        step("REQBUFS")
        rb = v4l2_requestbuffers()
        rb.count = self.args.buffers
        rb.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
        rb.memory = V4L2_MEMORY_MMAP
        fcntl.ioctl(self.fd, VIDIOC_REQBUFS, rb)
        # Wait for the first relay frame BEFORE queueing anything: vb2 turns
        # a QBUF with bytesused=0 into a full-plane (1 MiB) buffer, and the
        # gadget would then stream 1 MiB of stale memory per empty buffer,
        # which the host UVC decoder force-cuts at dwMaxPayloadTransferSize.
        first_frame = b""
        deadline = time.time() + 10.0
        while not first_frame and time.time() < deadline:
            first_frame, _ = self.source.latest() if self.source else (b"", 0)
            if not first_frame:
                time.sleep(0.05)
        if first_frame:
            self.last_frame = first_frame
            self.log(f"first relay frame {len(first_frame)}B, priming buffers")
        else:
            self.log("no relay frame yet — queueing empty priming buffers")

        for i in range(rb.count):
            step(f"QUERYBUF+mmap {i}")
            b = v4l2_buffer()
            b.index = i
            b.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
            b.memory = V4L2_MEMORY_MMAP
            fcntl.ioctl(self.fd, VIDIOC_QUERYBUF, b)
            # We write frames into these output buffers, and vb2's dma-sg
            # allocator rejects read-only mappings (EINVAL), so PROT_WRITE
            # is required. Map at the per-buffer offset QUERYBUF returned
            # (b.m) — offset 0 would alias every mapping onto buffer 0 and
            # corrupt every frame but the first.
            addr = _LIBC.mmap(None, b.length, 3, 1, self.fd, b.m)  # PROT_READ|PROT_WRITE, MAP_SHARED
            if not addr or addr == 0xFFFFFFFFFFFFFFFF:
                raise OSError(f"mmap of gadget buffer failed (errno={ctypes.get_errno()})")
            self.bufs.append((addr, b.length))
            n = min(len(self.last_frame), b.length)
            if n:
                ctypes.memmove(addr, self.last_frame, n)
            b.bytesused = n
            step(f"QBUF {i} ({n}B)")
            self.qbuf(b)
        step("STREAMON")
        on = ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT)
        fcntl.ioctl(self.fd, VIDIOC_STREAMON, on)
        self.streaming = True
        self.log(f"queued {rb.count} buffers, streaming")

    def subscribe_all(self):
        for ev in range(UVC_EVENT_CONNECT, UVC_EVENT_DATA + 1):
            sub = v4l2_event_subscription()
            sub.type = ev
            try:
                fcntl.ioctl(self.fd, VIDIOC_SUBSCRIBE_EVENT, sub)
            except OSError as exc:
                self.log(f"subscribe {ev:#x}: {exc}")

    def qbuf(self, b):
        fcntl.ioctl(self.fd, VIDIOC_QBUF, b)
        self.queued += 1

    def pump(self):
        """DQBUF one completed buffer, fill it with the newest frame, QBUF.

        Returns 'ok' (buffer recycled), 'empty' (nothing completed), or
        'reset' (the V4L2 queue needs recovery). Every camera-app open/
        close makes uvcvideo cycle the streaming interface, which bounces
        the gadget pullup and invalidates queued requests with ENODEV —
        so a QBUF failure here is routine and must never escape: a dead
        refill thread leaves the queue permanently empty and every app
        staring at a black camera.
        """
        b = v4l2_buffer()
        b.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
        b.memory = V4L2_MEMORY_MMAP
        try:
            fcntl.ioctl(self.fd, VIDIOC_DQBUF, b)
        except BlockingIOError:
            return "empty"
        except OSError as exc:
            self.log(f"DQBUF: {exc}")
            return "reset"
        self.queued -= 1

        frame, _seq = self.source.latest() if self.source else (b"", 0)
        if frame:
            self.last_frame = frame
        payload = self.last_frame

        addr, length = self.bufs[b.index]
        n = min(len(payload), length)
        if n:
            ctypes.memmove(addr, payload, n)
        b.bytesused = n
        b.flags = 0
        try:
            self.qbuf(b)
        except OSError as exc:
            self.log(f"QBUF buf {b.index}: {exc}")
            return "reset"
        if n:
            self.frames_sent += 1
        return "ok"

    def recover_stream(self):
        """Rebuild the V4L2 output queue after a gadget-side upset.

        STREAMOFF cancels everything: buffers stranded inside the UDC
        (host vanished mid-transfer, pullup bounce) come back through
        DQBUF, and still-queued ones return to userspace. Requeue all
        buffers with the freshest frame, then STREAMON again.
        """
        self.log("recovering gadget stream queue")
        try:
            off = ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT)
            fcntl.ioctl(self.fd, VIDIOC_STREAMOFF, off)
        except OSError as exc:
            self.log(f"STREAMOFF during recovery: {exc}")
            if exc.errno == errno.ENODEV:
                return False
        self.queued = 0
        drained = 0
        while True:
            b = v4l2_buffer()
            b.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
            b.memory = V4L2_MEMORY_MMAP
            try:
                fcntl.ioctl(self.fd, VIDIOC_DQBUF, b)
            except OSError:
                break
            drained += 1
        for i, (addr, length) in enumerate(self.bufs):
            n = min(len(self.last_frame), length)
            if n:
                ctypes.memmove(addr, self.last_frame, n)
            b = v4l2_buffer()
            b.index = i
            b.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
            b.memory = V4L2_MEMORY_MMAP
            b.bytesused = n
            b.flags = 0
            try:
                self.qbuf(b)
            except OSError as exc:
                self.log(f"requeue {i}: {exc}")
                return False
        try:
            on = ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT)
            fcntl.ioctl(self.fd, VIDIOC_STREAMON, on)
        except OSError as exc:
            self.log(f"STREAMON during recovery: {exc}")
            return False
        self.log(f"recovered: drained {drained}, requeued {len(self.bufs)} buffers")
        return True

    def send_response(self, data, retries=40):
        req = uvc_request_data()
        n = min(len(data), 60)
        req.length = n
        ctypes.memmove(req.data, data, n)
        for attempt in range(retries):
            try:
                fcntl.ioctl(self.fd, UVCIOC_SEND_RESPONSE, req)
                break
            except OSError as exc:
                # dummy_hcd completes ep0 transfers from a timer, so the
                # previous request can still be queued; right after a bus
                # reset it drains slower. A dropped response surfaces
                # host-side as a control timeout (-110) and fails the
                # whole reset_resume, so retry ~200ms before giving up.
                if exc.errno == errno.EBUSY and attempt + 1 < retries:
                    time.sleep(0.005)
                    continue
                self.log(f"UVCIOC_SEND_RESPONSE failed: {exc}")
                return
        if self.args.verbose:
            self.log(f"response len={n} data={bytes(data[:n]).hex()}")

    def drain_events(self):
        while True:
            ev = v4l2_event()
            try:
                fcntl.ioctl(self.fd, VIDIOC_DQEVENT, ev)
            except BlockingIOError:
                return
            except OSError as exc:
                # ENOENT = no events pending (normal on an idle poll tick).
                if exc.errno != errno.ENOENT:
                    self.log(f"DQEVENT: {exc}")
                return
            if self.args.verbose:
                self.log(f"event type={ev.type:#x} raw={bytes(ev).hex()}")
            try:
                self.handle_event(ev)
            except OSError as exc:
                self.log(f"event {ev.type:#x} handler: {exc}")

    def handle_event(self, ev):
        if ev.type == UVC_EVENT_SETUP:
            self.handle_setup(usb_ctrlrequest.from_buffer_copy(bytes(ev.u)[:8]))
        elif ev.type == UVC_EVENT_DATA:
            if self.pending_vc_set is not None:
                ud = uvc_request_data.from_buffer_copy(
                    bytes(ev.u)[:ctypes.sizeof(uvc_request_data)])
                unit, sel, length = self.pending_vc_set
                self.pending_vc_set = None
                n = min(max(ud.length, 0), length, len(ud.data))
                self.xu_cache[(unit, sel)] = bytes(ud.data[:n])
                if self.args.verbose:
                    self.log(f"VC SET_CUR unit={unit:#x} sel={sel:#x} "
                             f"-> {bytes(ud.data[:n]).hex()}")
            # SET_CUR payload arrived; the status stage needs an empty ack.
            self.send_response(b"")
        elif ev.type == UVC_EVENT_STREAMON:
            self.log("host stream on")
        elif ev.type == UVC_EVENT_STREAMOFF:
            # Bulk: the host re-selects alt 0 around stream start and the
            # kernel keeps the endpoint enabled, so we just keep feeding.
            self.log("host stream off (bulk: continuing)")
        elif ev.type == UVC_EVENT_CONNECT:
            speed = struct.unpack_from("<i", bytes(ev.u)[:4])[0]
            self.log(f"host connected (usb speed code {speed})")
        elif ev.type == UVC_EVENT_DISCONNECT:
            self.log("host disconnected")

    def handle_setup(self, ctrl):
        cs = ctrl.wValue >> 8
        intf = ctrl.wIndex & 0xFF
        direction_in = bool(ctrl.bRequestType & USB_DIR_IN)

        if self.args.verbose:
            self.log(f"SETUP type={ctrl.bRequestType:#04x} req={ctrl.bRequest:#04x} "
                     f"val={ctrl.wValue:#06x} idx={ctrl.wIndex:#06x} len={ctrl.wLength}")
        if (ctrl.bRequestType & 0x60) == USB_TYPE_CLASS and \
                intf == UVC_INTF_CONTROL and cs != 0:
            # Unit request on the VC interface: wValue >> 8 = control selector,
            # wIndex >> 8 = unit ID (XUs, camera terminal, processing unit).
            self.handle_vc_unit(ctrl, cs, ctrl.wIndex >> 8, direction_in)
            return
        if (ctrl.bRequestType & 0x60) != USB_TYPE_CLASS or \
                intf != UVC_INTF_STREAMING or \
                cs not in (UVC_VS_PROBE_CONTROL, UVC_VS_COMMIT_CONTROL):
            # VC-interface unit requests (GET_INFO/GET_CUR/GET_DEF on the
            # processing unit etc.): uvcvideo expects exactly wLength bytes;
            # GET_INFO 0x00 marks the control unsupported so it is not
            # queried further. An empty reply would surface as -EIO.
            if direction_in:
                if req_is(ctrl.bRequest, UVC_GET_INFO) and ctrl.wLength >= 1:
                    self.send_response(b"\x00")
                else:
                    self.send_response(bytes(ctrl.wLength))
            else:
                # OUT: queue the data-stage receive buffer; the payload
                # arrives as UVC_EVENT_DATA, whose ack is the status stage.
                self.send_response(bytes(ctrl.wLength))
            return

        if direction_in:
            if req_is(ctrl.bRequest, UVC_GET_LEN):
                self.send_response(struct.pack("<H", PROBE_SIZE))
            elif req_is(ctrl.bRequest, UVC_GET_INFO):
                self.send_response(bytes([0x03]))  # GET + SET supported
            elif req_is(ctrl.bRequest, UVC_GET_CUR, UVC_GET_MIN, UVC_GET_MAX,
                        UVC_GET_RES, UVC_GET_DEF):
                probe = pack_probe(self.fmt_index, 1,
                                   self.args.frame_interval, JPEG_MAX)
                self.send_response(probe[:min(ctrl.wLength, PROBE_SIZE)])
                return
            else:
                self.send_response(bytes(ctrl.wLength))
        else:
            # SET_CUR: queue the data-stage receive buffer for the probe/
            # commit payload. UVC_EVENT_DATA then carries the payload and
            # its ack completes the status stage.
            self.send_response(bytes(ctrl.wLength))

    def handle_vc_unit(self, ctrl, cs, unit, direction_in):
        tbl = XU_CONTROLS.get(unit)
        if tbl is None and unit == UVC_UNIT_CT:
            tbl = CT_CONTROLS
        entry = tbl.get(cs) if tbl else None
        if entry is None:
            # Unknown unit/selector: GET_INFO 0x00 marks it unsupported so
            # uvcvideo stops querying; other requests get a zeroed buffer.
            if direction_in:
                if req_is(ctrl.bRequest, UVC_GET_INFO) and ctrl.wLength >= 1:
                    self.send_response(b"\x00")
                else:
                    self.send_response(bytes(ctrl.wLength))
            else:
                self.send_response(bytes(ctrl.wLength))
            return
        length, get_set, default, maximum = entry
        if direction_in:
            if req_is(ctrl.bRequest, UVC_GET_LEN):
                self.send_response(struct.pack("<H", length))
            elif req_is(ctrl.bRequest, UVC_GET_INFO):
                self.send_response(bytes([0x03 if get_set else 0x01]))
            elif req_is(ctrl.bRequest, UVC_GET_MIN):
                self.send_response(bytes(length))
            elif req_is(ctrl.bRequest, UVC_GET_MAX):
                self.send_response(maximum[:length])
            elif req_is(ctrl.bRequest, UVC_GET_RES):
                self.send_response(b"\x01" + bytes(length - 1))
            elif req_is(ctrl.bRequest, UVC_GET_CUR, UVC_GET_DEF):
                val = self.xu_cache.get((unit, cs), default)
                self.send_response((val + bytes(length))[:length])
            else:
                self.send_response(bytes(ctrl.wLength))
        else:
            # SET_CUR: stash the target; the payload arrives as UVC_EVENT_DATA.
            self.pending_vc_set = (unit, cs, ctrl.wLength)
            self.send_response(bytes(ctrl.wLength))

    def close(self):
        try:
            off = ctypes.c_int(V4L2_BUF_TYPE_VIDEO_OUTPUT)
            fcntl.ioctl(self.fd, VIDIOC_STREAMOFF, off)
        except OSError:
            pass
        os.close(self.fd)


def req_is(got, *wanted):
    return got in wanted


# --------------------------------------------------------------------------
# discovery + main
# --------------------------------------------------------------------------

def find_gadget_node():
    for dev in sorted(glob.glob("/dev/video*")):
        try:
            fd = os.open(dev, os.O_RDWR)
        except OSError:
            continue
        try:
            cap = v4l2_capability()
            fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap)
            if bytes(cap.driver).rstrip(b"\0").decode() == "g_uvc":
                return dev
        except OSError:
            continue
        finally:
            os.close(fd)
    return None


def discover_mjpeg_index(g):
    for i in range(8):
        d = v4l2_fmtdesc()
        d.index = i
        d.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
        try:
            fcntl.ioctl(g.fd, VIDIOC_ENUM_FMT, d)
        except OSError:
            break
        if d.pixelformat == V4L2_PIX_FMT_MJPEG:
            return i + 1
    return 2  # uncompressed is format 1 in our configfs layout


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--device", help="gadget V4L2 node (default: auto-detect g_uvc)")
    ap.add_argument("--source", default="http://127.0.0.1:8766/stream.mjpg",
                    help="relay MJPEG stream URL")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--buffers", type=int, default=4)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()
    args.frame_interval = round(10_000_000 / args.fps)

    def log(msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    dev = args.device or find_gadget_node()
    if not dev:
        log("no g_uvc node found — run huddly-uvc-gadget.sh first (usb_f_uvcbulk + configfs)")
        return 1

    g = UvcGadget(dev, args, log)
    log(f"opened {dev} ({g.driver} on {g.bus})")

    src = MjpegSource(args.source, log)
    src.start()
    g.source = src

    try:
        g.setup_stream()
        g.fmt_index = discover_mjpeg_index(g)
        # Subscribing to SETUP flips the gadget pullup: enumeration happens here.
        g.subscribe_all()
        log("subscribed to UVC events — gadget should enumerate now (lsusb 2bd9:ba60)")
    except (OSError, RuntimeError) as exc:
        log(f"setup failed: {exc}")
        return 1

    stopping = []

    def bye(*_):
        stopping.append(True)
    signal.signal(signal.SIGINT, bye)
    signal.signal(signal.SIGTERM, bye)

    def refill_loop():
        """Return completed gadget buffers to the queue, paced to --fps.

        The gadget's poll() only signals *UVC control events* (SETUP,
        STREAMON, ...) — never buffer completions — so pumping from the
        poll loop deadlocks after the first few frames: the gadget's
        queue drains and the bulk stream stalls. DQBUF is non-blocking,
        so a dedicated refill thread handles completions.

        Each DQBUF -> refill -> QBUF cycle hands the host one UVC frame,
        so the refill rate *is* the frame rate. Pump at most one buffer
        per 1/--fps slot: the unpaced variant re-sent the same cached
        frame at wire speed (~800 duplicate fps), burning CPU and
        inflating app frame counters. A stall can never cause a
        catch-up burst because next_slot jumps to now; the 4-buffer
        queue absorbs the jitter. When the host is idle, nap briefly
        instead of spinning.

        The loop must outlive the host: app open/close cycles bounce
        the pullup and fault ioctls, so every error routes through
        recover_stream() instead of escaping the thread. A buffer that
        ends up stranded in the UDC (host vanished mid-transfer) also
        parks the queue below full depth — the progress watchdog
        notices and recovers.
        """
        interval = 1.0 / max(args.fps, 1)
        next_slot = time.monotonic()
        last_progress = time.monotonic()
        while not stopping:
            now = time.monotonic()
            if now < next_slot:
                time.sleep(min(next_slot - now, 0.005))
                continue
            next_slot = max(next_slot + interval, now)
            try:
                res = g.pump()
            except OSError as exc:
                g.log(f"pump: {exc}")
                res = "reset"
            if res == "ok":
                last_progress = now
            elif res == "reset":
                if g.recover_stream():
                    last_progress = time.monotonic()
                time.sleep(0.05)
            elif g.queued < len(g.bufs) and now - last_progress > 10:
                g.recover_stream()
                last_progress = now
            else:
                time.sleep(0.002)

    threading.Thread(target=refill_loop, name="refill", daemon=True).start()

    last_status = time.monotonic()
    poller = select.poll()
    poller.register(g.fd, select.POLLIN)
    while not stopping:
        events = poller.poll(250)
        g.drain_events()
        if time.monotonic() - last_status > 10:
            last_status = time.monotonic()
            frame, seq = src.latest()
            log(f"sent={g.frames_sent} src_seq={seq} latest={len(frame)}B inflight={g.queued}")
    g.close()
    src.stopflag = True
    log("exit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
