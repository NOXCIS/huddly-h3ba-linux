#!/usr/bin/env python3
"""V4L2 camera sanity test — list devices, probe capture, view a live feed.

No pip packages required. Uses v4l2-ctl when available, otherwise sysfs.
Viewer: ffplay (preferred) or gst-launch-1.0 autovideosink.

Examples:
  ./tests/cam-sanity.py --list
  ./tests/cam-sanity.py                    # auto-pick (prefers Huddly*, then capture)
  ./tests/cam-sanity.py -d /dev/video0
  ./tests/cam-sanity.py -d /dev/video0 --probe   # one-frame grab, no window
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SYSFS_V4L = Path("/sys/class/video4linux")


@dataclass
class VideoDevice:
    path: Path
    name: str
    driver: str
    index: int
    capture: bool
    output: bool

    @property
    def caps_label(self) -> str:
        if self.capture and self.output:
            return "capture+output"
        if self.capture:
            return "capture"
        if self.output:
            return "output (loopback sink — needs a producer, e.g. h3ba-relay)"
        return "unknown"


def run(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def sysfs_name(node: str) -> str:
    name_path = SYSFS_V4L / node / "name"
    try:
        return name_path.read_text().strip()
    except OSError:
        return node


def parse_v4l2_info(dev: Path) -> tuple[str, bool, bool]:
    """Return (driver, capture, output) from v4l2-ctl --info."""
    if not shutil.which("v4l2-ctl"):
        return "", False, False
    r = run(["v4l2-ctl", "-d", str(dev), "--info"])
    if r.returncode != 0:
        return "", False, False
    driver = ""
    for line in r.stdout.splitlines():
        if "Driver name" in line:
            driver = line.split(":", 1)[1].strip()
    capture = "Video Capture" in r.stdout
    output = "Video Output" in r.stdout
    return driver, capture, output


def list_devices() -> list[VideoDevice]:
    nodes = sorted(SYSFS_V4L.iterdir(), key=lambda p: int(p.name.replace("video", "")))
    out: list[VideoDevice] = []
    for entry in nodes:
        if not entry.name.startswith("video"):
            continue
        idx = int(entry.name.replace("video", ""))
        path = Path("/dev") / entry.name
        if not path.exists():
            continue
        name = sysfs_name(entry.name)
        driver, capture, output = parse_v4l2_info(path)
        out.append(
            VideoDevice(
                path=path,
                name=name,
                driver=driver,
                index=idx,
                capture=capture,
                output=output,
            )
        )
    return out


def print_devices(devices: list[VideoDevice]) -> None:
    if not devices:
        print("No /dev/video* nodes found.")
        return
    print(f"{'DEVICE':<14} {'INDEX':<6} {'CAPS':<42} {'NAME'}")
    print("-" * 90)
    for d in devices:
        print(f"{d.path!s:<14} {d.index:<6} {d.caps_label:<42} {d.name}")
    print()
    print("H3BA path: Huddly L1 loopback is OUTPUT until h3ba-relay feeds it.")
    print("  systemctl status h3ba-relay   journalctl -u h3ba-relay -n 30")
    print("H3SA path: USB Adapter is a normal UVC capture device (/dev/video0).")
    print("RTSP direct (no V4L2): curl http://127.0.0.1:8766/frame.jpg")


def resolve_device(arg: str | None, devices: list[VideoDevice]) -> VideoDevice:
    if not devices:
        sys.exit("No video devices found.")
    if arg is None:
        for d in devices:
            if re.search(r"huddly", d.name, re.I) and d.capture:
                return d
        for d in devices:
            if re.search(r"huddly", d.name, re.I):
                return d
        for d in devices:
            if d.capture:
                return d
        sys.exit(
            "No capture device found. Use --list and pick -d /dev/videoN, "
            "or start h3ba-relay for loopback / curl http://127.0.0.1:8766/frame.jpg."
        )
    if arg.isdigit():
        want = int(arg)
        for d in devices:
            if d.index == want:
                return d
        sys.exit(f"No device with index {want}.")
    path = Path(arg)
    for d in devices:
        if d.path == path:
            return d
    if path.exists():
        driver, capture, output = parse_v4l2_info(path)
        return VideoDevice(
            path=path,
            name=sysfs_name(path.name),
            driver=driver,
            index=int(path.name.replace("video", "")),
            capture=capture,
            output=output,
        )
    sys.exit(f"Device not found: {arg}")


def probe_one_frame(dev: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("ffmpeg not found; install ffmpeg for --probe")
        return False
    print(f"Probing {dev} (one frame via ffmpeg)…")
    r = run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "v4l2",
            "-i",
            str(dev),
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ],
        timeout=10,
    )
    if r.returncode == 0:
        print(f"OK: read one frame from {dev}")
        return True
    err = (r.stderr or r.stdout or "").strip()
    print(f"FAIL: {dev}: {err or 'unknown error'}")
    if "busy" in err.lower():
        print("  Device busy — close Cheese, browser tabs, other ffplay/ffmpeg readers.")
    if "not a video capture device" in err.lower():
        print("  Not a capture node — loopback sinks need a producer (h3ba-relay).")
    return False


def view_ffplay(dev: Path) -> None:
    ffplay = shutil.which("ffplay")
    if not ffplay:
        sys.exit("ffplay not found. Install: sudo apt install ffmpeg")
    print(f"Opening {dev} with ffplay (q or close window to quit)…")
    try:
        subprocess.run(
            [
                ffplay,
                "-f",
                "v4l2",
                "-loglevel",
                "warning",
                "-window_title",
                f"cam-sanity {dev}",
                "-i",
                str(dev),
            ],
            check=False,
        )
    except KeyboardInterrupt:
        pass


def view_gst(dev: Path) -> None:
    gst = shutil.which("gst-launch-1.0")
    if not gst:
        sys.exit("gst-launch-1.0 not found. Install: sudo apt install gstreamer1.0-tools")
    print(f"Opening {dev} with GStreamer (Ctrl+C to quit)…")
    try:
        subprocess.run(
            [
                gst,
                "v4l2src",
                f"device={dev}",
                "!",
                "videoconvert",
                "!",
                "autovideosink",
            ],
            check=False,
        )
    except KeyboardInterrupt:
        pass


def view_opencv(dev: Path) -> None:
    try:
        import cv2  # type: ignore
    except ImportError:
        return
    print(f"Opening {dev} with OpenCV (q to quit)…")
    cap = cv2.VideoCapture(str(dev))
    if not cap.isOpened():
        print(f"OpenCV could not open {dev}")
        return
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    print(f"Stream: {w}x{h} @ {fps:.1f} fps (reported)")
    while True:
        ok, frame = cap.read()
        if not ok:
            print("Frame read failed — producer gone or device stalled?")
            break
        cv2.imshow(f"cam-sanity {dev}", frame)
        if cv2.waitKey(1) & 0xFF == ord("q"):
            break
    cap.release()
    cv2.destroyAllWindows()


def view(dev: VideoDevice, backend: str) -> None:
    if not dev.capture:
        print(
            f"WARNING: {dev.path} ({dev.name}) is not advertised as Video Capture.\n"
            "  Loopback sinks are often OUTPUT-only at the kernel level;\n"
            "  Cheese/Firefox may still work via exclusive_caps while ffplay/ffmpeg fail.\n"
            "  Try: systemctl status h3ba-relay  or  curl http://127.0.0.1:8766/status.json."
        )
    if backend == "opencv":
        view_opencv(dev.path)
        return
    if backend == "ffplay":
        view_ffplay(dev.path)
        return
    if backend == "gst":
        view_gst(dev.path)
        return
    # auto: opencv if installed, else ffplay, else gst
    try:
        import cv2  # noqa: F401
        view_opencv(dev.path)
        return
    except ImportError:
        pass
    if shutil.which("ffplay"):
        view_ffplay(dev.path)
    else:
        view_gst(dev.path)


def main() -> None:
    parser = argparse.ArgumentParser(description="V4L2 camera sanity test")
    parser.add_argument(
        "-d",
        "--device",
        metavar="DEV",
        help="/dev/videoN or numeric index (default: auto-pick Huddly or first capture)",
    )
    parser.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List video devices and exit",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Read one frame with ffmpeg; no viewer window",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "ffplay", "gst", "opencv"),
        default="auto",
        help="Viewer backend (default: auto)",
    )
    args = parser.parse_args()

    devices = list_devices()
    if args.list:
        print_devices(devices)
        return

    dev = resolve_device(args.device, devices)
    print(f"Selected: {dev.path} — {dev.name} [{dev.caps_label}]")
    if dev.driver:
        print(f"Driver: {dev.driver}")

    if args.probe:
        ok = probe_one_frame(dev.path)
        sys.exit(0 if ok else 1)

    view(dev, args.backend)


if __name__ == "__main__":
    main()
