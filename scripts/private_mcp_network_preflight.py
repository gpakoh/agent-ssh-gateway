"""Validate the operator-selected existing private MCP network before rollout."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
from typing import Any

PRIVATE_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


PROFILE_ENV = "MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE"
NETWORK_VERIFIED_ENV = "MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED"
PROFILE_NAMES = frozenset({"readonly", "developer", "full"})


def resolve_private_client_profile(
    peer_count: int, origins: frozenset[str], tool_mode: str
) -> tuple[str, frozenset[str]]:
    """Shared runtime/deploy validation; an operator assertion is not an identity proof."""
    profile = os.environ.get(PROFILE_ENV, "readonly").strip()
    if profile not in PROFILE_NAMES:
        raise ValueError("invalid private MCP client profile")
    if profile == "readonly":
        return profile, origins
    if tool_mode != "mcp_client_write":
        raise ValueError("elevated private MCP profiles require mcp_client_write")
    if peer_count != 1:
        raise ValueError("elevated private MCP profiles require exactly one trusted client")
    extension_origins = frozenset(
        origin for origin in origins if re.fullmatch(r"chrome-extension://[a-p]{32}", origin)
    )
    if len(extension_origins) != 1:
        raise ValueError("elevated private MCP profiles require exactly one explicit Chromium extension Origin")
    if os.environ.get(NETWORK_VERIFIED_ENV) != "true":
        raise ValueError("elevated private MCP profile requires operator-verified network isolation and anti-spoofing")
    return profile, extension_origins


def private_address(value: str) -> ipaddress.IPv4Address:
    address = ipaddress.IPv4Address(value.strip())
    if not any(address in network for network in PRIVATE_NETWORKS):
        raise ValueError("private MCP requires exact RFC1918 addresses")
    return address


def validate_network(
    network: dict[str, Any], name: str, server: ipaddress.IPv4Address, peers: set[ipaddress.IPv4Address]
) -> None:
    if network.get("Name") != name or network.get("Driver") != "macvlan":
        raise ValueError("configured network is not the exact existing macvlan")
    subnets = []
    for item in network.get("IPAM", {}).get("Config", []):
        subnet = ipaddress.ip_network(item["Subnet"])
        if subnet.version == 4 and server in subnet:
            if server in {subnet.network_address, subnet.broadcast_address}:
                raise ValueError("MCP address is not a usable host")
            if item.get("Gateway") and server == ipaddress.ip_address(item["Gateway"]):
                raise ValueError("MCP address conflicts with gateway")
            if any(peer not in subnet or peer in {subnet.network_address, subnet.broadcast_address} for peer in peers):
                raise ValueError("trusted peers must be usable addresses on the private macvlan")
            if item.get("Gateway") and ipaddress.ip_address(item["Gateway"]) in peers:
                raise ValueError("network gateway cannot be a trusted client")
            subnets.append(subnet)
    if len(subnets) != 1:
        raise ValueError("MCP address must match exactly one macvlan IPv4 subnet")
    for endpoint in (network.get("Containers") or {}).values():
        raw = endpoint.get("IPv4Address")
        if not raw:
            continue
        address = ipaddress.ip_interface(raw).ip
        if address == server and endpoint.get("Name") != "mcp-server":
            raise ValueError("MCP address is already assigned to another container")
        if address in peers:
            raise ValueError("trusted client address is assigned to a Docker container")


def main() -> int:
    try:
        name = os.environ.get("MCP_STREAMABLE_HTTP_MACVLAN_NETWORK", "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            raise ValueError("invalid private MCP network name")
        server = private_address(os.environ["MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP"])
        peers = {
            private_address(value)
            for value in os.environ["MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS"].split(",")
        }
        if not peers or server in peers:
            raise ValueError("MCP listener and trusted clients must be distinct")
        if (
            os.environ.get("MCP_GATEWAY_TOOL_MODE", "mcp_client").strip().lower() not in {"mcp_client", "mcp_client_write"}
            or os.environ.get("MCP_CLIENT_SAFE_MODE", "true").strip().lower() not in {"1", "true", "yes"}
            or os.environ.get("MCP_ACCESS_PROFILE", "mcp_client_safe") != "mcp_client_safe"
        ):
            raise ValueError("private MCP network trust requires a supported private mode, safe flag and mcp_client_safe")
        origins = frozenset(
            value.strip()
            for value in os.environ.get("MCP_STREAMABLE_HTTP_ALLOWED_ORIGINS", "").split(",")
            if value.strip()
        )
        profile, _ = resolve_private_client_profile(
            len(peers), origins, os.environ.get("MCP_GATEWAY_TOOL_MODE", "mcp_client").strip().lower()
        )
        result = subprocess.run(
            ["docker", "network", "inspect", name],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        networks = json.loads(result.stdout)
        if len(networks) != 1:
            raise ValueError("expected exactly one network")
        validate_network(networks[0], name, server, peers)
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError, OSError) as exc:
        # Docker stderr/config payloads may contain unrelated internal details.
        if isinstance(exc, ValueError) and not isinstance(exc, (json.JSONDecodeError, ipaddress.AddressValueError)):
            print(f"Private MCP network preflight: NO-GO ({exc})", file=sys.stderr)
        else:
            print("Private MCP network preflight: NO-GO (invalid or unavailable configuration)", file=sys.stderr)
        return 1
    print(f"Private MCP network preflight: OK (profile={profile}; operator anti-spoofing required)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
