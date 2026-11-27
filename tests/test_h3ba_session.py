"""Unit tests for h3ba_session reconnect ladder and state persistence."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Import with patched paths so tests don't need /run/huddly-h3ba.
import sys

REPO_TOOLS = Path(__file__).resolve().parents[1] / "archive" / "pre-rust-python-tools"
sys.path.insert(0, str(REPO_TOOLS))

import h3ba_session as sess  # noqa: E402


class TestReconnectLadder(unittest.TestCase):
  def test_healthy_resets(self) -> None:
    self.assertEqual(sess.next_reconnect_delay(45.0, 600.0), 0.0)
    self.assertEqual(sess.next_reconnect_delay(120.0, 300.0), 0.0)

  def test_doa_escalates_x4_min_30_cap_600(self) -> None:
    self.assertEqual(sess.next_reconnect_delay(3.0, 0.0), 30.0)
    self.assertEqual(sess.next_reconnect_delay(5.0, 30.0), 120.0)
    self.assertEqual(sess.next_reconnect_delay(1.0, 120.0), 480.0)
    self.assertEqual(sess.next_reconnect_delay(0.5, 480.0), 600.0)
    self.assertEqual(sess.next_reconnect_delay(2.0, 600.0), 600.0)

  def test_mid_range_adds_30(self) -> None:
    self.assertEqual(sess.next_reconnect_delay(15.0, 0.0), 30.0)
    self.assertEqual(sess.next_reconnect_delay(20.0, 30.0), 60.0)
    self.assertEqual(sess.next_reconnect_delay(10.0, 570.0), 600.0)


class TestSessionState(unittest.TestCase):
  def setUp(self) -> None:
    self.tmp = tempfile.TemporaryDirectory()
    self.run_dir = Path(self.tmp.name)
    self.lock_path = self.run_dir / "rtsp.lock"
    self.state_path = self.run_dir / "session.json"
    self.patches = [
      mock.patch.object(sess, "RUN_DIR", self.run_dir),
      mock.patch.object(sess, "LOCK_PATH", self.lock_path),
      mock.patch.object(sess, "STATE_PATH", self.state_path),
    ]
    for p in self.patches:
      p.start()

  def tearDown(self) -> None:
    for p in self.patches:
      p.stop()
    self.tmp.cleanup()

  def test_save_load_roundtrip(self) -> None:
    sess.save_state(120.0, 12345.0)
    state = sess.load_state()
    self.assertEqual(state["backoff"], 120.0)
    self.assertEqual(state["last_end"], 12345.0)

  def test_record_session_end_updates_backoff(self) -> None:
    backoff = sess.record_session_end(2.0)
    self.assertEqual(backoff, 30.0)
    self.assertEqual(sess.get_backoff(), 30.0)
    backoff = sess.record_session_end(1.0)
    self.assertEqual(backoff, 120.0)

  def test_reset_cooldown(self) -> None:
    sess.save_state(300.0)
    sess.reset_cooldown()
    self.assertEqual(sess.get_backoff(), 0.0)

  def test_lease_exclusive(self) -> None:
    a = sess.SessionLease(blocking=False)
    b = sess.SessionLease(blocking=False)
    self.assertTrue(a.acquire())
    self.assertFalse(b.acquire())
    a.release()
    self.assertTrue(b.acquire())
    b.release()


if __name__ == "__main__":
  unittest.main()
