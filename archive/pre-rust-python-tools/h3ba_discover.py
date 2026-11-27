#!/usr/bin/env python3
"""Discover a Huddly IP camera on the H3BA lan78xx interface."""

from __future__ import annotations

import argparse
import re
import socket
import subprocess
import sys
from typing import Optional

WSDISCOVERY_PROBE = b"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:tns="http://schemas.xmlsoap.org/ws/2005/04/discovery">
<soap:Header><wsa:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</wsa:Action>
<wsa:MessageID>uuid:huddly-probe</wsa:MessageID><wsa:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</wsa:To></soap:Header>
<soap:Body><tns:Probe><tns:Types>dn:NetworkVideoTransmitter</tns:Types></tns:Probe></soap:Body></soap:Envelope>"""


def find_h3ba_iface() -> Optional[str]:
    out = subprocess.check_output(["ip", "-o", "link"], text=True)
    for line in out.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 3:
            continue
        iface = parts[1].strip()
        if iface == "lo":
            continue
        sysfs = f"/sys/class/net/{iface}/device/../idVendor"
        try:
            with open(f"/sys/class/net/{iface}/device/../idVendor") as f:
                vid = f.read().strip()
            with open(f"/sys/class/net/{iface}/device/../idProduct") as f:
                pid = f.read().strip()
        except OSError:
            continue
        if vid == "2bd9" and pid == "ba5e":
            return iface
    return None


def iface_host_ip(iface: str) -> str:
    out = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "dev", iface], text=True)
    for line in out.splitlines():
        match = re.search(r"inet (\S+)", line)
        if match:
            return match.group(1).split("/")[0]
    return "169.254.1.1"


def discover_camera_ip(iface: str, host_ip: str, timeout: float = 2.0) -> Optional[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host_ip, 0))
    sock.setsockopt(socket.SOL_SOCKET, 25, iface.encode())
    sock.sendto(WSDISCOVERY_PROBE, ("239.255.255.250", 3702))
    sock.settimeout(timeout)
    try:
        while True:
            data, addr = sock.recvfrom(65535)
            if addr[0].startswith("169.254."):
                return addr[0]
    except TimeoutError:
        return None
    finally:
        sock.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iface", help="H3BA network interface (auto-detect if omitted)")
    args = parser.parse_args()

    iface = args.iface or find_h3ba_iface()
    if not iface:
        print("H3BA network interface not found. Is the adapter plugged in?", file=sys.stderr)
        return 1

    host_ip = iface_host_ip(iface)
    camera_ip = discover_camera_ip(iface, host_ip)
    if not camera_ip:
        print(f"No camera found on {iface} ({host_ip}).", file=sys.stderr)
        return 2

    print(camera_ip)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
