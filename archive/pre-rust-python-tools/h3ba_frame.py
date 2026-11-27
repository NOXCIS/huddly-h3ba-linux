"""Shared JPEG frame quality checks for RTSP/MJPEG pipelines."""

from __future__ import annotations

MIN_FRAME_MAX = 24
MAX_DARK_FRAC = 0.55
MIN_MEAN = 25.0
MIN_TOP_MEAN = 12.0
DARK_CUTOFF = 16


def frame_quality(frame: bytes) -> tuple[bool, str]:
    """Return (ok, reason). Reject black, corrupt, and partial-recovery frames.

    Runs on every drained frame, so all statistics come from PIL's
    C-level histogram instead of a per-pixel Python loop: the old
    pixel walk (~1M iterations per 720p frame) throttled the RTSP
    drain loop and backed frames up inside the camera.
    """
    try:
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(frame))
        im.load()
        gray = im.convert("L")
    except Exception:
        return False, "corrupt jpeg"

    w, h = gray.size
    if w < 640 or h < 480:
        return False, "frame too small"

    total = w * h
    hist = gray.histogram()
    dark = sum(hist[:DARK_CUTOFF])
    lum_sum = sum(bin_no * count for bin_no, count in enumerate(hist))
    peak = max((bin_no for bin_no, count in enumerate(hist) if count), default=0)

    top_rows = max(1, h // 3)
    top_hist = gray.crop((0, 0, w, top_rows)).histogram()
    top_sum = sum(bin_no * count for bin_no, count in enumerate(top_hist))

    mean = lum_sum / total
    top_mean = top_sum / (w * top_rows)
    if peak < MIN_FRAME_MAX:
        return False, "black frame"
    if dark / total > MAX_DARK_FRAC:
        return False, "mostly black / partial frame"
    if mean < MIN_MEAN:
        return False, "too dark"
    if top_mean < MIN_TOP_MEAN and mean < 45:
        return False, "corrupted partial frame"
    return True, ""
