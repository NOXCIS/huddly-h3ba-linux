#!/usr/bin/env python3
"""Return an RTSP URL for a Huddly IP camera using gRPC GetVideoFormats."""

from __future__ import annotations

import argparse
import re
import sys

import grpc

RTSP_TEMPLATE_RE = re.compile(
    rb"rtsp://%s:554/(?:main-video|preview-video)\?width=\d+&height=\d+"
)


def get_stream_url(camera_ip: str, width: int = 1280, height: int = 720) -> str:
    channel = grpc.insecure_channel(
        f"{camera_ip}:50051",
        options=[("grpc.max_receive_message_length", 10 * 1024 * 1024)],
    )
    grpc.channel_ready_future(channel).result(timeout=3)
    stub = channel.unary_unary(
        "/huddly.HuddlyService/GetVideoFormats",
        request_serializer=lambda _: b"",
        response_deserializer=lambda data: data,
    )
    payload = stub(b"")
    templates = [m.group(0).decode("ascii", "ignore") for m in RTSP_TEMPLATE_RE.finditer(payload)]
    if not templates:
        raise RuntimeError("camera did not return any RTSP URLs")

    wanted = f"width={width}&height={height}"
    for template in templates:
        if wanted in template:
            return template.replace("%s", camera_ip)
    return templates[0].replace("%s", camera_ip)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("camera_ip", help="Camera IPv4 address (e.g. from h3ba_discover.py)")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    args = parser.parse_args()

    try:
        print(get_stream_url(args.camera_ip, args.width, args.height))
    except Exception as exc:
        print(f"failed to query camera: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
