"""Unit tests for h3ba_frame.frame_quality: verdicts, parity, and speed."""

from __future__ import annotations

import io
import random
import sys
import time
import unittest
from pathlib import Path

REPO_TOOLS = Path(__file__).resolve().parents[1] / "archive" / "pre-rust-python-tools"
sys.path.insert(0, str(REPO_TOOLS))

from PIL import Image  # noqa: E402

import h3ba_frame as hf  # noqa: E402


def _jpeg(img: Image.Image, quality: int = 90) -> bytes:
  buf = io.BytesIO()
  img.save(buf, format="JPEG", quality=quality)
  return buf.getvalue()


def _naive(frame: bytes) -> tuple[bool, str]:
  """Original per-pixel implementation, kept as the reference oracle."""
  try:
    im = Image.open(io.BytesIO(frame))
    im.load()
    gray = im.convert("L")
  except Exception:
    return False, "corrupt jpeg"

  w, h = gray.size
  if w < 640 or h < 480:
    return False, "frame too small"

  px = gray.load()
  total = w * h
  dark = 0
  lum_sum = 0
  peak = 0
  top_sum = 0
  top_n = w * max(1, h // 3)
  for y in range(h):
    for x in range(w):
      v = px[x, y]
      lum_sum += v
      peak = max(peak, v)
      if v < 16:
        dark += 1
      if y < h // 3:
        top_sum += v

  mean = lum_sum / total
  top_mean = top_sum / top_n
  if peak < hf.MIN_FRAME_MAX:
    return False, "black frame"
  if dark / total > hf.MAX_DARK_FRAC:
    return False, "mostly black / partial frame"
  if mean < hf.MIN_MEAN:
    return False, "too dark"
  if top_mean < hf.MIN_TOP_MEAN and mean < 45:
    return False, "corrupted partial frame"
  return True, ""


def _noise(size: tuple[int, int], low: int = 0, high: int = 256) -> Image.Image:
  rng = random.Random(size[0] * 1000 + low * 10 + high)
  data = bytes(rng.randrange(low, high) for _ in range(size[0] * size[1]))
  return Image.frombytes("L", size, data)


class TestFrameQualityVerdicts(unittest.TestCase):
  def test_normal_frame_ok(self) -> None:
    img = Image.new("RGB", (1280, 720), (128, 128, 128))
    self.assertEqual(hf.frame_quality(_jpeg(img)), (True, ""))

  def test_black_frame(self) -> None:
    img = Image.new("RGB", (1280, 720), (0, 0, 0))
    self.assertEqual(hf.frame_quality(_jpeg(img)), (False, "black frame"))

  def test_mostly_black_partial_frame(self) -> None:
    img = Image.new("RGB", (1280, 720), (0, 0, 0))
    for x in range(0, 64, 2):
      for y in range(0, 64, 2):
        img.putpixel((x, y), (255, 255, 255))
    self.assertEqual(
      hf.frame_quality(_jpeg(img)), (False, "mostly black / partial frame")
    )

  def test_too_dark(self) -> None:
    img = Image.new("RGB", (1280, 720), (24, 24, 24))
    ok, reason = hf.frame_quality(_jpeg(img, quality=100))
    self.assertFalse(ok)
    self.assertEqual(reason, "too dark")

  def test_corrupted_partial_frame(self) -> None:
    img = Image.new("RGB", (1280, 720), (60, 60, 60))
    img.paste((5, 5, 5), (0, 0, 1280, 240))
    self.assertEqual(
      hf.frame_quality(_jpeg(img)), (False, "corrupted partial frame")
    )

  def test_frame_too_small(self) -> None:
    img = Image.new("RGB", (320, 240), (128, 128, 128))
    self.assertEqual(hf.frame_quality(_jpeg(img)), (False, "frame too small"))

  def test_corrupt_bytes(self) -> None:
    self.assertEqual(hf.frame_quality(b"not a jpeg"), (False, "corrupt jpeg"))

  def test_truncated_jpeg(self) -> None:
    frame = _jpeg(Image.new("RGB", (1280, 720), (128, 128, 128)))
    self.assertEqual(hf.frame_quality(frame[: len(frame) // 3])[1], "corrupt jpeg")


class TestFrameQualityParity(unittest.TestCase):
  def test_matches_naive_reference(self) -> None:
    cases = [
      Image.new("L", (640, 480), 0).convert("RGB"),
      Image.new("L", (640, 480), 24).convert("RGB"),
      Image.new("L", (640, 480), 128).convert("RGB"),
      Image.new("L", (1280, 720), 60).convert("RGB"),
      _noise((640, 480)),
      _noise((640, 480), 0, 32),
      _noise((640, 480), 40, 80),
      _noise((1280, 720)),
    ]
    for img in cases:
      frame = _jpeg(img if img.mode == "RGB" else img.convert("RGB"))
      with self.subTest(size=img.size):
        self.assertEqual(hf.frame_quality(frame), _naive(frame))


class TestFrameQualitySpeed(unittest.TestCase):
  def test_720p_check_is_fast(self) -> None:
    frame = _jpeg(_noise((1280, 720)))
    runs = 5
    start = time.perf_counter()
    for _ in range(runs):
      ok, reason = hf.frame_quality(frame)
      self.assertTrue(ok, reason)
    avg = (time.perf_counter() - start) / runs
    self.assertLess(
      avg, 0.1, f"frame_quality averaged {avg * 1000:.0f} ms per 720p frame"
    )


if __name__ == "__main__":
  unittest.main()
