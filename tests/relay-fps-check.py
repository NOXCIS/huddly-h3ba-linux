#!/usr/bin/env python3
"""Acceptance check for the h3ba-relay MJPEG endpoint.

Polls /status.json and fails when the relay is not live, when the frame
counter stops advancing, or when the sustained frame rate stays below the
threshold. Run against a streaming relay:

  ./tests/relay-fps-check.py                 # 15s window, >= 20 fps
  ./tests/relay-fps-check.py --seconds 60 --min-fps 25
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request


def fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=3) as resp:
        return json.load(resp)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8766/status.json")
    parser.add_argument("--seconds", type=float, default=15.0)
    parser.add_argument("--min-fps", type=float, default=20.0)
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args()

    start = time.monotonic()
    samples: list[tuple[float, int, float]] = []
    while time.monotonic() - start < args.seconds:
        try:
            status = fetch(args.url)
        except Exception as exc:  # noqa: BLE001
            print(f"FAIL: cannot read {args.url}: {exc}")
            return 1
        if not status.get("live"):
            detail = status.get("error") or "no good frame yet"
            print(f"FAIL: relay not live: {detail}")
            return 1
        samples.append(
            (
                time.monotonic() - start,
                int(status.get("frames", 0)),
                float(status.get("fps", 0.0)),
            )
        )
        time.sleep(args.interval)

    if len(samples) < 2:
        print("FAIL: not enough status samples")
        return 1

    span = samples[-1][0] - samples[0][0]
    advanced = samples[-1][1] - samples[0][1]
    drain_fps = advanced / span if span > 0 else 0.0
    warm = [fps for _, _, fps in samples[2:]] or [fps for _, _, fps in samples]
    avg_fps = sum(warm) / len(warm)
    final = fetch(args.url)

    print(
        f"window {span:.1f}s, frames +{advanced}, drain {drain_fps:.1f} fps, "
        f"relay-reported {avg_fps:.1f} fps, "
        f"last frame {final.get('last_frame_age_s')}s ago, "
        f"mirror_alive={final.get('mirror_alive')}"
    )

    failed = False
    if advanced <= 0:
        print("FAIL: frame counter did not advance")
        failed = True
    if drain_fps < args.min_fps:
        print(f"FAIL: drain {drain_fps:.1f} fps below minimum {args.min_fps}")
        failed = True
    if avg_fps < args.min_fps:
        print(f"FAIL: relay-reported {avg_fps:.1f} fps below minimum {args.min_fps}")
        failed = True
    if failed:
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
