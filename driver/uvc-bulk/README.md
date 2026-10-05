# usb_f_uvcbulk — bulk-streaming UVC gadget function (out-of-tree, DKMS)

A copy of the in-kernel USB Video Class gadget function (`usb_f_uvc`, Linux
6.12) patched for **bulk streaming endpoints**, registered under the configfs
function name **`uvcbulk`** so it coexists with the stock ISO-only module.

## Why

`dummy_hcd` (the only UDC available on a plain laptop) does not emulate
isochronous transfers, so the stock `usb_f_uvc` can never bind there. UVC
itself allows bulk streaming endpoints (that is what real bulk UVC cameras
such as the Huddly H3SA use); only the in-kernel gadget function lacks them.

## What the patch changes (`patches/0001-*.patch`)

- `f_uvc.c`: bulk streaming interface descriptor (single alternate setting),
  FS/HS/SS bulk endpoint descriptor sets, `set_alt`/`get_alt` handling for the
  alt-0-only interface, endpoint attribute setup, function renamed `uvcbulk`.
- `u_uvc.h` / `uvc_configfs.c`: new `streaming_bulk` configfs attribute.
- `uvc_queue.c` / `uvc_video.c`: bulk data path — request size decoupled from
  ISO packet math (`bulk_req_size` module parameter, default 16 KiB requests).

## Build / install

Handled by `driver/install-h3ba.sh` (sources are copied to
`/usr/src/huddly-uvcbulk-0.1` and built with `dkms build/install --force`).
Manual equivalent:

```bash
sudo cp -a . /usr/src/huddly-uvcbulk-0.1
sudo make -C /usr/src/huddly-uvcbulk-0.1 clean
sudo dkms add -m huddly-uvcbulk -v 0.1
sudo dkms build -m huddly-uvcbulk -v 0.1 --force
sudo dkms install -m huddly-uvcbulk -v 0.1 --force
```

DKMS rebuilds automatically for new kernels (`AUTOINSTALL=yes`).

## Use

```bash
sudo driver/huddly-uvc-gadget.sh               # configfs gadget on dummy_udc
sudo python3 tools/h3ba-uvc-gadget-feed.py     # gadget-side app (see header)
```

Once the feeder opens the gadget's V4L2 output node and subscribes to UVC
events, the gadget pullup goes up, `dummy_hcd` enumerates the device, stock
`uvcvideo` binds it, and the camera shows up as `2bd9:ba60 Huddly L1 (H3BA
virtual UVC)` in `lsusb`.

## Maintaining across kernel versions

The vendored sources under `drivers/usb/gadget/function/` track the Debian
kernel the module is built against. When a kernel update changes the UVC
gadget API, re-diff against the pristine sources (`/usr/src/linux-source-*/`
or kernel.org), update the vendored files, and refresh the patch with:

```bash
diff -u linux-source-<new>/drivers/usb/gadget/function/f_uvc.c \
        drivers/usb/gadget/function/f_uvc.c > patches/0001-....patch
```
