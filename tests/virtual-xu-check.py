#!/usr/bin/env python3
"""Verify the virtual UVC gadget's Huddly extension units from the host side.

The gadget enumerates as 2bd9:ba60 over dummy_hcd and binds to uvcvideo like
a real webcam. This script finds that V4L2 node and exercises the two Huddly
XUs (autozoom f6acc829-..., genius a8bd5df2-...) through UVCIOC_CTRL_QUERY —
the same path Huddly's XU-API tools take against a real H3SA.

Usage:  sudo ./tests/virtual-xu-check.py [device]
        sudo ./tests/virtual-xu-check.py /dev/video2
"""
import ctypes
import fcntl
import os
import sys

UVCIOC_CTRL_QUERY = 0xC0107521  # _IOWR('u', 0x21, uvc_xu_control_query), 64-bit

UVC_GET_CUR = 0x81
UVC_SET_CUR = 0x01
UVC_GET_INFO = 0x86

# selector -> (name, length, writable)
CHECKS = [
    (0x09, "autozoom available", 1, False),
    (0x0A, "autozoom on/off", 1, True),
    (0x0B, "framing mode", 1, True),
    (0x13, "software version", 8, False),
    (0x02, "genius framing", 1, True),
    (0x07, "people count ctl", 1, True),
    (0x08, "people count read", 1, False),
]


class uvc_xu_control_query(ctypes.Structure):
    _fields_ = [("unit", ctypes.c_uint8),
                ("selector", ctypes.c_uint8),
                ("query", ctypes.c_uint8),
                ("size", ctypes.c_uint16),
                ("data", ctypes.POINTER(ctypes.c_char))]


def find_gadget_device():
    """Return the /dev/video node of the 2bd9:ba60 gadget, or None."""
    usbx = None
    for dev in os.listdir("/sys/bus/usb/devices"):
        path = f"/sys/bus/usb/devices/{dev}"
        try:
            vid = open(f"{path}/idVendor").read().strip()
            pid = open(f"{path}/idProduct").read().strip()
        except OSError:
            continue
        if vid == "2bd9" and pid == "ba60":
            usbx = path
            break
    if not usbx:
        return None
    nodes = []
    stack = [usbx]
    while stack:
        cur = stack.pop()
        try:
            entries = os.listdir(cur)
        except OSError:
            continue
        if cur.endswith("video4linux"):
            nodes.extend(f"/dev/{e}" for e in entries if e.startswith("video"))
        for e in entries:
            nxt = os.path.join(cur, e)
            if e in ("bus", "power", "subsystem") or os.path.islink(nxt):
                continue
            if os.path.isdir(nxt):
                stack.append(nxt)
    return nodes[0] if nodes else None


def query(fd, unit, selector, q, size, data=b""):
    db = ctypes.create_string_buffer(max(size, 1))
    if data:
        db.raw = data.ljust(size, b"\x00")
    s = uvc_xu_control_query()
    s.unit = unit
    s.selector = selector
    s.query = q
    s.size = size
    s.data = ctypes.cast(db, ctypes.POINTER(ctypes.c_char))
    fcntl.ioctl(fd, UVCIOC_CTRL_QUERY, s)
    return db.raw[:size]


def main():
    dev = sys.argv[1] if len(sys.argv) > 1 else find_gadget_device()
    if not dev or not os.path.exists(dev):
        print("gadget video node not found (it enumerates only while the "
              "feeder runs) — pass /dev/videoN explicitly")
        return 1
    print(f"testing {dev}")
    fd = os.open(dev, os.O_RDWR)
    failures = 0

    for sel, name, length, writable in CHECKS:
        unit = None
        for candidate in range(1, 8):
            try:
                query(fd, candidate, sel, UVC_GET_INFO, 1)
                unit = candidate
                break
            except OSError:
                continue
        if unit is None:
            print(f"FAIL {name}: selector 0x{sel:02x} not advertised on any unit")
            failures += 1
            continue
        try:
            cur = query(fd, unit, sel, UVC_GET_CUR, length)
            print(f"OK   {name} (unit {unit}, sel 0x{sel:02x}): {cur.hex()}")
            if writable:
                new = b"\x01" + bytes(length - 1)
                query(fd, unit, sel, UVC_SET_CUR, length, new)
                back = query(fd, unit, sel, UVC_GET_CUR, length)
                ok = back == new
                print(f"{'OK  ' if ok else 'FAIL'} {name}: SET 0x01 -> "
                      f"read-back {back.hex()}")
                failures += 0 if ok else 1
        except OSError as exc:
            print(f"FAIL {name}: {exc}")
            failures += 1

    os.close(fd)
    print("all good" if not failures else f"{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
