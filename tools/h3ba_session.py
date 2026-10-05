"""Shared RTSP session ownership and reconnect pacing for H3BA tools.

The camera allows exactly one RTSP session and punishes rapid reconnects.
All tools must coordinate through the flock lease and shared cooldown state.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path
from typing import IO

RUN_DIR = Path("/run/huddly-h3ba")
LOCK_PATH = RUN_DIR / "rtsp.lock"
STATE_PATH = RUN_DIR / "session.json"


def ensure_run_dir() -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)


def next_reconnect_delay(data_lifetime: float, current: float) -> float:
    """How long to wait before opening the next RTSP session.

    The camera's RTSP server refuses rapid reconnections: a session opened
    too soon after the previous one ends dies within ~3s, and after heavy
    hammering the grudge deepens — observed 2026-08-25: even 90s idle bought
    only dead-on-arrival sessions, while ~11 minutes of complete silence
    healed it. Escalate hard (30s -> 120s -> 480s -> 600s cap) until a
    session sticks; a healthy run resets to immediate retries.
    """
    if data_lifetime >= 45.0:
        return 0.0
    if data_lifetime < 10.0:
        return min(max(current * 4.0, 30.0), 600.0)
    return min(current + 30.0, 600.0)


def load_state() -> dict:
    ensure_run_dir()
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {"backoff": 0.0, "last_end": 0.0}


def save_state(backoff: float, last_end: float | None = None) -> None:
    ensure_run_dir()
    state = load_state()
    state["backoff"] = backoff
    if last_end is not None:
        state["last_end"] = last_end
    STATE_PATH.write_text(json.dumps(state))


def record_session_end(data_lifetime: float) -> float:
    """Update shared cooldown after a session ends; return new backoff."""
    state = load_state()
    backoff = next_reconnect_delay(data_lifetime, state.get("backoff", 0.0))
    save_state(backoff, time.time())
    return backoff


def get_backoff() -> float:
    return load_state().get("backoff", 0.0)


def reset_cooldown() -> None:
    save_state(0.0, time.time())


def reap_legacy_relays() -> None:
    """One-shot cleanup of pre-refactor or stray RTSP client processes."""
    for pattern in (
        r"gst-launch-1\.0.*rtspsrc.*v4l2sink",
        r"gst-launch-1\.0.*rtspsrc.*pipewiresink",
        r"gst-launch-1\.0.*rtspsrc.*main-video",
        r"ffmpeg.*rtsp://.*main-video",
    ):
        subprocess.run(["pkill", "-f", pattern], capture_output=True)


class SessionLease:
    """Exclusive flock lease for the camera's single RTSP session."""

    def __init__(self, blocking: bool = True) -> None:
        self._blocking = blocking
        self._fd: IO[str] | None = None
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self) -> bool:
        ensure_run_dir()
        self._fd = open(LOCK_PATH, "w")
        flags = fcntl.LOCK_EX
        if not self._blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(self._fd.fileno(), flags)
        except BlockingIOError:
            self._fd.close()
            self._fd = None
            return False
        self._held = True
        self._fd.write(f"{os.getpid()}\n")
        self._fd.flush()
        return True

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._fd.close()
            self._fd = None
        self._held = False

    def __enter__(self) -> SessionLease:
        if not self.acquire():
            raise RuntimeError("another process holds the RTSP session lease")
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
