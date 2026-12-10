"""Read-only IPv4-only private MCP endpoint route witness.

Executed using the existing container's Python, without iproute2, extra
capabilities or host namespace access. Only the exact Docker endpoint's
interface is inspected. The main IPv4 route table and IPv6 routes must
show no route through that interface other than the connected IPv4 subnet.
This is not a substitute for the operator's physical isolation/anti-spoof
attestation, nor a proof about arbitrary host policy routing.
"""
from __future__ import annotations

import fcntl
import ipaddress
import re
import socket
import struct
import sys
from pathlib import Path

_OK = "private MCP endpoint route proof: OK"
_MAX_ROUTE_BYTES = 131072


def _read_table(path: str) -> str:
    with Path(path).open("r", encoding="ascii") as stream:
        result = stream.read(_MAX_ROUTE_BYTES + 1)
    if len(result) > _MAX_ROUTE_BYTES:
        raise ValueError("route table exceeds observation budget")
    return result


def _interface(expected: ipaddress.IPv4Interface, mac: str) -> str:
    matches = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            request = struct.pack("256s", name.encode("ascii"))
            try:
                address = fcntl.ioctl(sock.fileno(), 0x8915, request)
            except OSError:
                continue  # Interfaces without an IPv4 address.
            if socket.inet_ntoa(address[20:24]) != str(expected.ip):
                continue
            mask = fcntl.ioctl(sock.fileno(), 0x891B, request)
            hardware = fcntl.ioctl(sock.fileno(), 0x8927, request)
            actual_mac = ":".join(f"{byte:02x}" for byte in hardware[18:24])
            if socket.inet_ntoa(mask[20:24]) != str(expected.netmask) or actual_mac != mac:
                raise ValueError("private endpoint address/mask/MAC mismatch")
            matches.append(name)
    if len(matches) != 1:
        raise ValueError("private endpoint interface is missing or ambiguous")
    return matches[0]


def verify_routes(
    ipv4: str, ipv6: str, interface: str, expected: ipaddress.IPv4Interface,
) -> None:
    rows = ipv4.splitlines()
    if not rows or rows[0].split()[:4] != ["Iface", "Destination", "Gateway", "Flags"]:
        raise ValueError("invalid IPv4 route table")
    direct = 0
    for row in rows[1:]:
        fields = row.split()
        if len(fields) != 11:
            raise ValueError("invalid IPv4 route row")
        if fields[0] != interface:
            continue
        destination, gateway, flags, mask = fields[1], fields[2], fields[3], fields[7]
        if not all(re.fullmatch(r"[0-9a-fA-F]{8}", value) for value in (destination, gateway, mask)):
            raise ValueError("invalid IPv4 route address")
        if (
            ipaddress.IPv4Address(bytes.fromhex(destination)[::-1]) != expected.network.network_address
            or int(gateway, 16) != 0
            or ipaddress.IPv4Address(bytes.fromhex(mask)[::-1]) != expected.netmask
            or int(flags, 16) & 3 != 1
        ):
            raise ValueError("private interface has a non-connected IPv4 route")
        direct += 1
    if direct != 1:
        raise ValueError("private interface must have exactly one connected IPv4 route")
    for row in ipv6.splitlines():
        fields = row.split()
        if len(fields) != 10:
            raise ValueError("invalid IPv6 route row")
        if fields[-1] == interface:
            raise ValueError("IPv4-only private interface has an IPv6 route")


def main() -> int:
    try:
        if len(sys.argv) != 3 or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", sys.argv[2]):
            raise ValueError("invalid endpoint identity")
        expected = ipaddress.IPv4Interface(sys.argv[1])
        interface = _interface(expected, sys.argv[2])
        verify_routes(
            _read_table("/proc/net/route"), _read_table("/proc/net/ipv6_route"),
            interface, expected,
        )
        if _interface(expected, sys.argv[2]) != interface:
            raise ValueError("endpoint interface changed during observation")
    except (OSError, ValueError):
        print("private MCP endpoint route proof: NO-GO", file=sys.stderr)
        return 1
    print(_OK)
    return 0


if __name__ == "__main__":
    sys.exit(main())
