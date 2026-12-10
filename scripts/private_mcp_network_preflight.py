"""Validate the operator-selected existing private MCP network before rollout."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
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
    network: dict[str, Any], name: str, server: ipaddress.IPv4Address, peers: set[ipaddress.IPv4Address],
    *, shared: bool = False,
    endpoint_probe: Callable[
        [dict[str, Any], str, dict[str, Any], ipaddress.IPv4Interface], None
    ] | None = None,
) -> str:
    if network.get("Name") != name or network.get("Driver") != "macvlan":
        raise ValueError("configured network is not the exact existing macvlan")
    if shared and network.get("Internal") is not True:
        raise ValueError("elevated private MCP requires a dedicated internal macvlan")
    subnets = []
    ipam = network.get("IPAM", {})
    configurations = ipam.get("Config", [])
    reserved_gateway = False
    for item in configurations:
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
            if shared:
                if item.get("Gateway"):
                    # Older Docker default IPAM allocates the first host even
                    # for internal macvlan. Only qualify that exact reservation,
                    # never an arbitrary configured router or a new attachment.
                    if (
                        ipam.get("Driver") != "default"
                        or ipam.get("Options") not in ({}, None)
                        or len(configurations) != 1
                        or network.get("EnableIPv6") is not False
                        or ipaddress.ip_address(item["Gateway"]) != subnet.network_address + 1
                        or not (network.get("Options") or {}).get("parent")
                    ):
                        raise ValueError("elevated private MCP network has an unsupported IPAM gateway")
                    reserved_gateway = True
                reserved = {
                    ipaddress.ip_address(value)
                    for value in (item.get("AuxiliaryAddresses") or {}).values()
                }
                if not peers <= reserved:
                    raise ValueError("elevated private MCP peers must be reserved in IPAM")
            subnets.append(subnet)
    if len(subnets) != 1:
        raise ValueError("MCP address must match exactly one macvlan IPv4 subnet")
    owner = "none"
    owner_id = ""
    owner_endpoint: dict[str, Any] = {}
    for container_id, endpoint in (network.get("Containers") or {}).items():
        raw = endpoint.get("IPv4Address")
        endpoint_name = endpoint.get("Name")
        if not raw:
            if shared:
                raise ValueError("unexpected endpoint in dedicated private MCP network")
            continue
        address = ipaddress.ip_interface(raw).ip
        if address in peers:
            raise ValueError("trusted client address is assigned to a Docker container")
        if address == server:
            if endpoint_name not in {"mcp-server", "mcp-oauth"} or owner != "none":
                raise ValueError("MCP address is already assigned to another container")
            owner = endpoint_name
            owner_id, owner_endpoint = container_id, endpoint
        elif shared:
            raise ValueError("unexpected endpoint in dedicated private MCP network")
    if reserved_gateway:
        if owner != "mcp-oauth" or endpoint_probe is None:
            raise ValueError("elevated private MCP IPAM reservation requires existing endpoint route proof")
        interface = ipaddress.IPv4Interface(owner_endpoint["IPv4Address"])
        if interface.network != subnets[0] or owner_endpoint.get("IPv6Address") != "":
            raise ValueError("private MCP endpoint subnet or IPv6 mismatch")
        endpoint_probe(network, owner_id, owner_endpoint, interface)
    return owner


def _docker_output(argv: list[str], *, source: str | None = None) -> str:
    result = subprocess.run(
        argv, input=source, capture_output=True, text=True, check=True, timeout=15,
    )
    if len(result.stdout) > 262144:
        raise ValueError("private MCP Docker observation exceeds budget")
    return result.stdout


def _verify_existing_endpoint_route(
    network: dict[str, Any], container_id: str, endpoint: dict[str, Any],
    interface: ipaddress.IPv4Interface,
) -> None:
    """Confirm the existing internal endpoint, not merely IPAM metadata.

    No Docker mutation, new container or elevated capability. Re-observe
    the exact container/network after the in-container read-only witness.
    """
    network_id = network.get("Id", "")
    endpoint_id = endpoint.get("EndpointID", "")
    mac = endpoint.get("MacAddress", "")
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
        for value in (network_id, container_id, endpoint_id)
    ) or not isinstance(mac, str) or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
        raise ValueError("private MCP endpoint identity is invalid")
    template = (
        '[{{json .Id}},{{json .Name}},{{json .State.Running}},'
        '{{json .State.StartedAt}},{{json .NetworkSettings.Networks}}]'
    )
    inspect_args = ["docker", "container", "inspect", "--format", template, container_id]
    observed = json.loads(_docker_output(inspect_args))
    if (
        not isinstance(observed, list) or len(observed) != 5
        or observed[:2] != [container_id, "/mcp-oauth"] or observed[2] is not True
        or not isinstance(observed[3], str) or not observed[3]
        or not isinstance(observed[4], dict)
    ):
        raise ValueError("private MCP existing container identity mismatch")
    attachment = observed[4].get(network["Name"])
    if not isinstance(attachment, dict) or any(
        attachment.get(key) != value
        for key, value in {
            "NetworkID": network_id, "EndpointID": endpoint_id,
            "IPAddress": str(interface.ip), "IPPrefixLen": interface.network.prefixlen,
            "MacAddress": mac, "Gateway": "", "IPv6Gateway": "", "GlobalIPv6Address": "",
        }.items()
    ):
        raise ValueError("private MCP endpoint has a gateway or changed attachment identity")
    source = Path(__file__).with_name("private_mcp_route_probe.py").read_text(encoding="utf-8")
    if _docker_output(
        ["docker", "exec", "-i", container_id, "python3", "-", str(interface), mac],
        source=source,
    ).strip() != "private MCP endpoint route proof: OK":
        raise ValueError("private MCP endpoint route proof did not complete")
    if (
        json.loads(_docker_output(inspect_args)) != observed
        or json.loads(_docker_output(["docker", "network", "inspect", network["Name"]])) != [network]
    ):
        raise ValueError("private MCP network or container changed during route observation")


def main() -> int:
    attachment_plan = sys.argv[1:] == ["--attachment-plan"]
    if sys.argv[1:] and not attachment_plan:
        print("Private MCP network preflight: NO-GO (invalid arguments)", file=sys.stderr)
        return 1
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
        networks = json.loads(_docker_output(["docker", "network", "inspect", name]))
        if len(networks) != 1:
            raise ValueError("expected exactly one network")
        owner = validate_network(
            networks[0], name, server, peers, shared=profile != "readonly",
            endpoint_probe=_verify_existing_endpoint_route,
        )
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError, OSError) as exc:
        # Docker stderr/config payloads may contain unrelated internal details.
        if isinstance(exc, ValueError) and not isinstance(exc, (json.JSONDecodeError, ipaddress.AddressValueError)):
            print(f"Private MCP network preflight: NO-GO ({exc})", file=sys.stderr)
        else:
            print("Private MCP network preflight: NO-GO (invalid or unavailable configuration)", file=sys.stderr)
        return 1
    target = "mcp-server" if profile == "readonly" else "mcp-oauth"
    print(
        f"Private MCP network preflight: OK (profile={profile}; owner={owner}; target={target}; "
        "operator anti-spoofing required)",
        file=sys.stderr if attachment_plan else sys.stdout,
    )
    if attachment_plan:
        print(f"{owner} {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
