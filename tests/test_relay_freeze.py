"""Unit tests for relay freeze detection (FrameReader duplicate tracking)."""

from __future__ import annotations

import importlib.util
import io
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_TOOLS = Path(__file__).resolve().parents[1] / "archive" / "pre-rust-python-tools"
sys.path.insert(0, str(REPO_TOOLS))

from PIL import Image  # noqa: E402


def _load_supervisor():
  spec = importlib.util.spec_from_file_location(
    "relay_supervisor", REPO_TOOLS / "h3ba-relay-supervisor.py"
  )
  module = importlib.util.module_from_spec(spec)
  assert spec.loader is not None
  spec.loader.exec_module(module)
  return module


relay = _load_supervisor()


def _noise_jpeg(seed: int) -> bytes:
  rng = random.Random(seed)
  data = bytes(rng.randrange(64, 200) for _ in range(640 * 480))
  img = Image.frombytes("L", (640, 480), data)
  buf = io.BytesIO()
  img.save(buf, format="JPEG", quality=90)
  return buf.getvalue()


def _black_jpeg() -> bytes:
  buf = io.BytesIO()
  Image.new("RGB", (640, 480), (0, 0, 0)).save(buf, format="JPEG", quality=90)
  return buf.getvalue()


class TestFrameReaderFreeze(unittest.TestCase):
  def test_dup_streak_tracks_identical_frames(self) -> None:
    reader = relay.FrameReader()
    first = _noise_jpeg(1)
    second = _noise_jpeg(2)

    reader._set_frame(first)
    self.assertEqual(reader.dup_streak(), 0)
    reader._set_frame(second)
    self.assertEqual(reader.dup_streak(), 0)
    reader._set_frame(second)
    self.assertEqual(reader.dup_streak(), 1)
    reader._set_frame(second)
    self.assertEqual(reader.dup_streak(), 2)
    reader._set_frame(first)
    self.assertEqual(reader.dup_streak(), 0)

  def test_rejected_frames_do_not_count_as_duplicates(self) -> None:
    reader = relay.FrameReader()
    black = _black_jpeg()
    reader._set_frame(black)
    reader._set_frame(black)
    self.assertEqual(reader.dup_streak(), 0)
    self.assertEqual(reader.snapshot()[4], 2)  # raw arrivals still counted

  def test_metrics_start_empty(self) -> None:
    reader = relay.FrameReader()
    self.assertEqual(reader.metrics(), (0.0, 0.0))
    reader._set_frame(_noise_jpeg(3))
    fps, age = reader.metrics()
    self.assertEqual(fps, 0.0)
    self.assertGreaterEqual(age, 0.0)


class TestAdvertisedFormat(unittest.TestCase):
  def test_roundtrip(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / "loopback-format"
      with mock.patch.object(relay, "FORMAT_PATH", path):
        self.assertEqual(relay.load_advertised_format(), "")
        relay.save_advertised_format("1920x1080")
        self.assertEqual(relay.load_advertised_format(), "1920x1080")

  def test_save_is_best_effort(self) -> None:
    with mock.patch.object(relay, "FORMAT_PATH", Path("/nonexistent/x")):
      relay.save_advertised_format("1920x1080")  # must not raise


if __name__ == "__main__":
  unittest.main()
