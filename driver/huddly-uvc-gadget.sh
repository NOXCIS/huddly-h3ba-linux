#!/usr/bin/env bash
# huddly-uvc-gadget.sh — virtual UVC camera over the dummy_hcd loopback.
#
# Creates a configfs gadget bound to dummy_udc that uses the DKMS
# usb_f_uvcbulk function (bulk streaming endpoints — dummy_hcd cannot do
# isochronous). The same kernel enumerates the device on its virtual host
# bus, uvcvideo binds it, and it shows up as a real UVC webcam in lsusb:
#
#   2bd9:ba60 Huddly L1 (H3BA virtual UVC)
#
# Video path: h3ba-relay -> MJPEG -> h3ba-uvc-gadget-feed.py (gadget /dev/videoX)
#             -> usb_f_uvcbulk -> dummy_hcd -> uvcvideo -> /dev/videoY (apps)
set -euo pipefail

GADGET_NAME=huddly-virtual
CONFIGFS=/sys/kernel/config
DIR=$CONFIGFS/usb_gadget/$GADGET_NAME
FUNC=uvcbulk.0

VID=0x2bd9        # Huddly
PID=0xba60        # Virtual UVC (H3BA relay-backed)
WIDTH=${H3BA_WIDTH:-1280}
HEIGHT=${H3BA_HEIGHT:-720}
FPS=${H3BA_FPS:-30}

INTERVAL=$((10000000 / FPS))   # dwFrameInterval, 100ns units

log() { echo "huddly-uvc-gadget: $*"; }

# --- prerequisites ---------------------------------------------------------

modprobe configfs 2>/dev/null || true
mountpoint -q "$CONFIGFS" || mount -t configfs none "$CONFIGFS"
modprobe libcomposite
modprobe dummy_hcd
modprobe uvcvideo
modprobe usb_f_uvcbulk || {
    log "ERROR: usb_f_uvcbulk not found — is the huddly-uvcbulk DKMS package installed?"
    exit 1
}

# --- teardown of a previous instance ---------------------------------------
# configfs must be unwound bottom-up: symlinks first, then created groups;
# default groups die together with their parent rmdir.
if [ -d "$DIR" ]; then
    log "removing previous gadget instance"
    echo "" > "$DIR/UDC" 2>/dev/null || true
    rm -f "$DIR"/configs/*/f1 2>/dev/null || true
    rmdir "$DIR"/configs/* 2>/dev/null || true
    f="$DIR/functions/$FUNC"
    rm -f "$f"/streaming/class/fs/h "$f"/streaming/class/hs/h \
          "$f"/streaming/class/ss/h "$f"/streaming/header/h/u \
          "$f"/streaming/header/h/m "$f"/control/header/h/u \
          "$f"/control/header/h/m "$f"/control/class/fs/h \
          "$f"/control/class/ss/h 2>/dev/null || true
    rmdir "$f"/control/extensions/* "$f"/control/extensions 2>/dev/null || true
    rmdir "$f"/streaming/uncompressed/u/* "$f"/streaming/uncompressed/u \
          "$f"/streaming/mjpeg/m/* "$f"/streaming/mjpeg/m \
          "$f"/streaming/header/h "$f"/control/header/h 2>/dev/null || true
    rmdir "$f" 2>/dev/null || true
    rmdir "$DIR"/strings/* 2>/dev/null || true
    # configfs teardown is asynchronous w.r.t. internal refs; retry briefly.
    ok=""
    for _ in 1 2 3 4 5; do
        rmdir "$DIR" 2>/dev/null && { ok=1; break; }
        sleep 0.2
    done
    [ -n "$ok" ] || { log "ERROR: could not remove $DIR"; exit 1; }
fi

mkdir -p "$DIR"
cd "$DIR"

echo "$VID" > idVendor
echo "$PID" > idProduct
echo 0x0100 > bcdDevice
echo 0x0200 > bcdUSB

mkdir -p strings/0x409
echo "Huddly" > strings/0x409/manufacturer
echo "Huddly L1 (H3BA virtual UVC)" > strings/0x409/product
echo "H3BAVIRT0001" > strings/0x409/serialnumber

mkdir -p "functions/$FUNC"

# Bulk streaming: dummy_hcd has no isochronous support, so the custom
# usb_f_uvcbulk function exposes bulk endpoints instead (like the real H3SA).
echo 1 > "functions/$FUNC/streaming_bulk"
echo 1024 > "functions/$FUNC/streaming_maxpacket"
echo 0 > "functions/$FUNC/streaming_maxburst"
echo "Huddly L1 (H3BA virtual UVC)" > "functions/$FUNC/function_name"

# --- UVC control (VC) interface descriptors --------------------------------

mkdir -p "functions/$FUNC/control/header/h"
ln -s "functions/$FUNC/control/header/h" "functions/$FUNC/control/class/fs/h"
ln -s "functions/$FUNC/control/header/h" "functions/$FUNC/control/class/ss/h"

# --- camera terminal (unit 1): advertise zoom absolute (selector 0x0b) ------
# uvcvideo reads terminal bmControls as ONE BIT per control with a COMPACT
# numbering (reserved CT selectors 0x08/0x0a consume no bit): bit 9 = zoom
# absolute (verified empirically — bit 10 yields the hollow zoom_continuous).
# Keep the stock AE-mode bit (bit 1).
# NOTE 1: configfs attribute names are camelCase (bmControls, not bm_controls);
#         a wrong name fails O_CREAT with EACCES.
# NOTE 2: configfs runs the store handler per write(), so multi-line values
#         MUST be written in ONE syscall — the bash printf/echo builtins
#         split at every \n (line buffering) and only the last line lands.
#         /usr/bin/printf buffers and writes once.
/usr/bin/printf '0x02\n0x02\n0x00\n' \
    > "functions/$FUNC/control/terminal/camera/default/bmControls"

# --- Huddly extension units (parity with the real camera / XU-API) ----------
# GUIDs + selectors from Huddly's public XU-API table; unit IDs are assigned
# by creation order (CT/PU/OT consume 1-3, so these become 4 and 5).
EXTDIR="functions/$FUNC/control/extensions"

# Unit 4 — f6acc829-acdb-e511-8424-f39068f75511 (autozoom/software version)
mkdir -p "$EXTDIR/xu4"
echo 2 > "$EXTDIR/xu4/baSourceID"
printf '\x29\xc8\xac\xf6\xdb\xac\x11\xe5\x84\x24\xf3\x90\x68\xf7\x55\x11' \
    > "$EXTDIR/xu4/guidExtensionCode"
# bmControls: ONE BIT per selector (uvcvideo reads it that way):
# sel 9 -> bit 8, sel 10 -> bit 9, sel 11 -> bit 10, sel 19 -> bit 18
# -> bmControls 00 07 04 00 00
/usr/bin/printf '0x00\n0x07\n0x04\n' > "$EXTDIR/xu4/bmControls"
echo 19 > "$EXTDIR/xu4/bNumControls"

# Unit 5 — a8bd5df2-1a98-474e-8dd0-d92672d194fa (genius framing/people count)
mkdir -p "$EXTDIR/xu5"
echo 2 > "$EXTDIR/xu5/baSourceID"
printf '\xf2\x5d\xbd\xa8\x98\x1a\x4e\x47\x8d\xd0\xd9\x26\x72\xd1\x94\xfa' \
    > "$EXTDIR/xu5/guidExtensionCode"
# sel 2 -> bit 1, sel 7 -> bit 6, sel 8 -> bit 7 -> bmControls c2
/usr/bin/printf '0xc2\n' > "$EXTDIR/xu5/bmControls"
echo 8 > "$EXTDIR/xu5/bNumControls"

# --- UVC streaming (VS) descriptors: uncompressed YUY2 + MJPEG -------------

cd "functions/$FUNC/streaming"

mkdir -p header/h

# Format 1: uncompressed YUY2 (fresh groups default to the YUY2 GUID)
mkdir -p uncompressed/u
echo 16 > uncompressed/u/bBitsPerPixel
mkdir -p "uncompressed/u/${HEIGHT}p"
echo "$WIDTH" > "uncompressed/u/${HEIGHT}p/wWidth"
echo "$HEIGHT" > "uncompressed/u/${HEIGHT}p/wHeight"
echo $((WIDTH * HEIGHT * 16 * FPS / 8)) > "uncompressed/u/${HEIGHT}p/dwMinBitRate"
echo $((WIDTH * HEIGHT * 16 * FPS / 8)) > "uncompressed/u/${HEIGHT}p/dwMaxBitRate"
echo $((WIDTH * HEIGHT * 2)) > "uncompressed/u/${HEIGHT}p/dwMaxVideoFrameBufferSize"
echo "$INTERVAL" > "uncompressed/u/${HEIGHT}p/dwDefaultFrameInterval"
echo "$INTERVAL" > "uncompressed/u/${HEIGHT}p/dwFrameInterval"

# Format 2: MJPEG (what the feeder actually pushes; 1 MiB frame buffer cap)
mkdir -p mjpeg/m
mkdir -p "mjpeg/m/${HEIGHT}p"
echo "$WIDTH" > "mjpeg/m/${HEIGHT}p/wWidth"
echo "$HEIGHT" > "mjpeg/m/${HEIGHT}p/wHeight"
echo $((WIDTH * HEIGHT * 2 * FPS)) > "mjpeg/m/${HEIGHT}p/dwMinBitRate"
echo $((WIDTH * HEIGHT * 2 * FPS)) > "mjpeg/m/${HEIGHT}p/dwMaxBitRate"
echo 1048576 > "mjpeg/m/${HEIGHT}p/dwMaxVideoFrameBufferSize"
echo "$INTERVAL" > "mjpeg/m/${HEIGHT}p/dwDefaultFrameInterval"
echo "$INTERVAL" > "mjpeg/m/${HEIGHT}p/dwFrameInterval"

ln -s uncompressed/u header/h/u
ln -s mjpeg/m header/h/m
ln -s header/h class/fs/h
ln -s header/h class/hs/h
ln -s header/h class/ss/h

# --- configuration ----------------------------------------------------------

cd "$DIR"
mkdir -p configs/c.1
echo 250 > configs/c.1/MaxPower
ln -s "functions/$FUNC" configs/c.1/f1

UDC=$(ls /sys/class/udc | grep -m1 '^dummy_udc' || true)
if [ -z "$UDC" ]; then
    log "ERROR: no dummy_udc found in /sys/class/udc"
    exit 1
fi
echo "$UDC" > UDC

# The function binds deactivated (bind_deactivated): the gadget pullup stays
# down, and uvc_function_connect() only fires when h3ba-uvc-gadget-feed.py
# opens the gadget V4L2 node and subscribes to UVC events. Enumeration
# (and its appearance in lsusb) is therefore expected *after* the feeder
# starts, not here.
sleep 1
STATE=$(cat "/sys/class/udc/$UDC/state" 2>/dev/null || echo unknown)
lsusb | grep -q "2bd9:ba60" && {
    log "OK: virtual UVC camera visible in lsusb"
} || {
    log "gadget bound to $UDC (state: $STATE) — device enumerates once"
    log "h3ba-uvc-gadget-feed.py opens $DIR/functions/$FUNC (see README)"
}
