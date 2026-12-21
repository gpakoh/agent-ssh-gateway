"""Private MCP deployment retains its explicit static address and rejects conflicts."""

from __future__ import annotations

import ipaddress
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import private_mcp_network_preflight as preflight
from scripts.private_mcp_network_preflight import (
    NETWORK_VERIFIED_ENV,
    PROFILE_ENV,
    private_address,
    resolve_private_client_profile,
    validate_network,
)
from scripts.private_mcp_route_probe import verify_routes

ROOT = Path(__file__).resolve().parents[1]
SERVER = ipaddress.IPv4Address("192.168.56.20")
PEERS = {ipaddress.IPv4Address("192.168.56.10")}


@pytest.fixture
def network():
    return {
        "Name": "existing-private",
        "Driver": "macvlan",
        "IPAM": {"Config": [{"Subnet": "192.168.56.0/24", "Gateway": "192.168.56.1"}]},
        "Containers": {},
    }


def test_existing_network_is_reused(network):
    validate_network(network, "existing-private", SERVER, PEERS)


@pytest.mark.parametrize("value", ["0.0.0.0", "127.0.0.1", "8.8.8.8", "192.168.56.0/24"])
def test_only_exact_private_addresses(value):
    with pytest.raises(ValueError):
        private_address(value)


def test_wrong_driver_is_rejected(network):
    network["Driver"] = "bridge"
    with pytest.raises(ValueError, match="macvlan"):
        validate_network(network, "existing-private", SERVER, PEERS)


def test_wrong_network_name_is_rejected(network):
    with pytest.raises(ValueError, match="macvlan"):
        validate_network(network, "different", SERVER, PEERS)


@pytest.mark.parametrize("address", ["192.168.56.0", "192.168.56.255", "192.168.56.1", "192.168.55.20"])
def test_unusable_server_rejected(network, address):
    with pytest.raises(ValueError):
        validate_network(network, "existing-private", ipaddress.IPv4Address(address), PEERS)


def test_wrong_peer_subnet_rejected(network):
    with pytest.raises(ValueError, match="trusted peers"):
        validate_network(network, "existing-private", SERVER, {ipaddress.IPv4Address("192.168.55.10")})


def test_conflicting_container_rejected(network):
    network["Containers"]["id"] = {"Name": "other", "IPv4Address": f"{SERVER}/24"}
    with pytest.raises(ValueError, match="already assigned"):
        validate_network(network, "existing-private", SERVER, PEERS)


def test_existing_mcp_assignment_is_allowed(network):
    network["Containers"]["id"] = {"Name": "mcp-server", "IPv4Address": f"{SERVER}/24"}
    validate_network(network, "existing-private", SERVER, PEERS)


def test_trusted_client_cannot_be_a_docker_endpoint(network):
    network["Containers"]["id"] = {"Name": "other", "IPv4Address": "192.168.56.10/24"}
    with pytest.raises(ValueError, match="trusted client"):
        validate_network(network, "existing-private", SERVER, PEERS)


EXTENSION = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def test_readonly_is_default(monkeypatch):
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    assert resolve_private_client_profile(2, frozenset(), "mcp_client") == ("readonly", frozenset())


@pytest.mark.parametrize("profile", ["developer", "full"])
def test_elevated_profile_requires_explicit_controls(monkeypatch, profile):
    monkeypatch.setenv(PROFILE_ENV, profile)
    monkeypatch.delenv(NETWORK_VERIFIED_ENV, raising=False)
    origins = frozenset({EXTENSION, "http://localhost:3000"})
    with pytest.raises(ValueError, match="network isolation"):
        resolve_private_client_profile(1, origins, "mcp_client_write")
    monkeypatch.setenv(NETWORK_VERIFIED_ENV, "true")
    assert resolve_private_client_profile(1, origins, "mcp_client_write") == (
        profile, frozenset({EXTENSION}),
    )
    for count, values, mode in [
        (0, origins, "mcp_client_write"),
        (2, origins, "mcp_client_write"),
        (1, origins, "mcp_client"),
        (1, frozenset(), "mcp_client_write"),
        (1, frozenset({"chrome-extension://*"}), "mcp_client_write"),
        (1, frozenset({EXTENSION, "chrome-extension://" + "b" * 32}), "mcp_client_write"),
    ]:
        with pytest.raises(ValueError):
            resolve_private_client_profile(count, values, mode)


@pytest.mark.parametrize("value", ["", "FULL", "admin", "*"])
def test_unknown_profile_rejected(monkeypatch, value):
    monkeypatch.setenv(PROFILE_ENV, value)
    with pytest.raises(ValueError, match="invalid private MCP client profile"):
        resolve_private_client_profile(1, frozenset({EXTENSION}), "mcp_client_write")


def test_compose_uses_existing_network_and_env_address():
    overlay = yaml.safe_load((ROOT / "docker" / "compose.private-mcp.example.yml").read_text())
    assert set(overlay["services"]) == {"mcp-server"}
    service = overlay["services"]["mcp-server"]
    assert service["networks"]["internal_net"] == {}
    assert service["networks"]["private_mcp_macvlan"]["ipv4_address"].startswith(
        "${MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP:"
    )
    assert overlay["networks"]["private_mcp_macvlan"]["external"] is True
    assert overlay["networks"]["private_mcp_macvlan"]["name"].startswith(
        "${MCP_STREAMABLE_HTTP_MACVLAN_NETWORK:"
    )


def test_private_compose_full_access_requires_bearer_and_reuses_admin_credentials():
    overlay = yaml.safe_load((ROOT / "docker" / "compose.private-mcp-full.example.yml").read_text())
    service = overlay["services"]["mcp-server"]
    env = service["environment"]
    assert env["MCP_GATEWAY_TOOL_MODE"] == "mcp_client_write"
    assert env["MCP_ACCESS_PROFILE"] == "full"
    assert env["MCP_GATEWAY_WRITE_MODE"] == "full"
    assert env["MCP_STREAMABLE_HTTP_FULL_ACCESS_ENABLED"] == "true"
    from examples.mcp_server.tool_scopes import get_profile_scopes

    assert set(env["MCP_TOKEN_SCOPES"].split(",")) == set(get_profile_scopes("full"))
    assert env["GATEWAY_API_KEY"].startswith("${MCP_OAUTH_GATEWAY_API_KEY:")
    assert env["GITEA_TOKEN"].startswith("${GITEA_TOKEN:")
    assert env["GITEA_API_BASE"] == "${GITEA_API_BASE:-}"
    assert env["MCP_GATEWAY_PROJECT_ROOT"].startswith("${MCP_OAUTH_PROJECT_ROOT:")
    assert env["GATEWAY_SSH_KEY_PATH"] == "/app/ssh_key"
    assert env["MCP_SSH_TARGETS_FILE"] == "/run/ssh-targets/targets.json"
    assert env["MCP_SSH_TARGET_KEY_DIR"] == "/run/ssh-targets/keys"
    assert env["SITE_MEDIA_WORKER_TOKEN"].startswith("${SITE_MEDIA_WORKER_TOKEN:")
    assert env["MEDIA_API_BASE_URL"] == "http://media-processing:8091"
    assert env["WORKSPACE_READONLY"] == "false"
    assert service["networks"]["media_net"] == {}
    assert overlay["networks"]["media_net"]["external"] is True
    assert env["MCP_AGENT_FLEET_GENERATION_RECOVERY"] == "false"
    assert env["OPENCODE_UPGRADE_GATE_ENABLED"] == "false"
    # Host-proxy mode: no macvlan attachment in this overlay, and trusted-IP
    # settings are cleared explicitly so stale docker/.env values cannot
    # re-enable network-only auth alongside the full Bearer profile.
    assert "private_mcp_macvlan" not in service.get("networks", {})
    assert env["MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS"] == ""
    assert env["MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP"] == ""
    assert env["MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE"] == "readonly"
    assert env["MCP_STREAMABLE_HTTP_TRUSTED_NETWORK_VERIFIED"] == "false"
    volumes = service["volumes"]
    assert any(isinstance(v, dict) and v.get("target") == "/var/run/docker.sock" and
               v.get("bind", {}).get("create_host_path") is False for v in volumes)
    assert any(isinstance(v, dict) and v.get("target") == "/app/ssh_key" and
               v.get("read_only") is True for v in volumes)
    assert "mcp_oauth_data:/app/data" not in volumes
    assert service["group_add"] == ["${DOCKER_GROUP_GID:-116}"]


def test_full_bearer_overlay_is_forward_only_not_reused_for_rollback():
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    assert 'MCP_PRIVATE_FULL_BRIDGE_ENABLED:-false' in source
    assert 'PRIVATE_MCP_FULL_BRIDGE_ENABLED' in source
    full_forward = 'COMPOSE="$COMPOSE -f docker/compose.private-mcp-full.example.yml"'
    # Two forward paths: legacy macvlan listener and host-proxy mode.
    assert source.count(full_forward) == 2
    assert source.index(full_forward) < source.index('PRIVATE_MCP_ROLLBACK_OWNER="$PRIVATE_MCP_PREVIOUS_ATTACHMENT"')
    rollback_start = source.index('COMPOSE="${PRIVATE_MCP_BASE_COMPOSE:-$COMPOSE}"')
    rollback_end = source.index('if ! deploy_services "$PREVIOUS_GATEWAY_IMAGE"', rollback_start)
    rollback = source[rollback_start:rollback_end]
    assert "docker/compose.private-mcp-full.example.yml" not in rollback
    assert 'COMPOSE="$COMPOSE -f $PRIVATE_MCP_ROLLBACK_OVERLAY"' in rollback
    base = yaml.safe_load((ROOT / "docker" / "compose.private-mcp.example.yml").read_text())
    assert "environment" not in base["services"]["mcp-server"]


def test_host_proxy_full_mode_applies_full_overlay_without_macvlan():
    """MCP_PRIVATE_FULL_BRIDGE_ENABLED=true with no macvlan/trusted-IP
    settings must select the full overlay directly on the base stack, and
    rollback must restore the base stack only (no rollback overlay)."""
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    start = source.index('PRIVATE_MCP_NETWORK="${MCP_STREAMABLE_HTTP_MACVLAN_NETWORK:-}"')
    end = source.index('GATEWAY_REPO=', start)
    rollback_start = source.index('if [ "$SITE_MEDIA_FIRST_ATTACHMENT" = "true" ]; then')
    rollback_end = source.index('if ! deploy_services "$PREVIOUS_GATEWAY_IMAGE"', rollback_start)
    script = """
set -euo pipefail
ROOT=.
BASE_COMPOSE=fake-compose
COMPOSE=$BASE_COMPOSE
MCP_PRIVATE_FULL_BRIDGE_ENABLED=true
MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE=readonly
fake-compose() { :; }
log() { :; }
PREVIOUS_GATEWAY_IMAGE=old
PREVIOUS_MCP_IMAGE=old
PREVIOUS_SSHD_IMAGE=old
PREVIOUS_OVERLAY_IMAGE=-
PREVIOUS_OVERLAY_BASE=-
DEPLOY_OVERLAY_IMAGE=stale-image
DEPLOY_OVERLAY_BASE=stale-base
SITE_MEDIA_FIRST_ATTACHMENT=false
""" + source[start:end] + """
printf 'DEPLOY=%s\\n' "$COMPOSE"
""" + source[rollback_start:rollback_end] + """
printf 'ROLLBACK=%s\\nOWNER=%s\\n' "$COMPOSE" "${PRIVATE_MCP_TARGET_OWNER:-}"
"""
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True, timeout=10,
    )
    assert result.stdout.splitlines() == [
        "DEPLOY=fake-compose -f docker/compose.private-mcp-full.example.yml",
        "ROLLBACK=fake-compose",
        "OWNER=",
    ]


@pytest.mark.parametrize("env_name", [
    "MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS",
    "MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP",
])
def test_host_proxy_full_mode_rejects_stale_trusted_ip_settings(env_name):
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    start = source.index('PRIVATE_MCP_NETWORK="${MCP_STREAMABLE_HTTP_MACVLAN_NETWORK:-}"')
    end = source.index('GATEWAY_REPO=', start)
    script = """
set -euo pipefail
ROOT=.
BASE_COMPOSE=fake-compose
COMPOSE=$BASE_COMPOSE
MCP_PRIVATE_FULL_BRIDGE_ENABLED=true
""" + f'{env_name}=10.10.20.2\n' + source[start:end]
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert "trusted-IP settings require the private macvlan listener" in result.stderr


def test_deploy_preflight_precedes_replacement_and_rollback_retains_overlay():
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    assert source.index("private_mcp_network_preflight.py") < source.index('docker pull "$GATEWAY_REPO:$DEPLOY_TAG"')
    assert "docker/compose.private-mcp.example.yml" in source
    assert "docker/compose.private-mcp-shared.example.yml" in source
    rollback = source[source.index('if [ "$SITE_MEDIA_FIRST_ATTACHMENT" = "true" ]'): ]
    assert 'if [ -n "${PRIVATE_MCP_ROLLBACK_OVERLAY:-}" ]' in rollback
    assert 'PRIVATE_MCP_TARGET_OWNER="${PRIVATE_MCP_ROLLBACK_OWNER:-}"' in rollback
    assert 'if [ "${SSH_TARGETS_OVERLAY_ENABLED:-false}" = "true" ]' in rollback


@pytest.fixture
def isolated_network(network):
    network["Internal"] = True
    config = network["IPAM"]["Config"][0]
    del config["Gateway"]
    config["AuxiliaryAddresses"] = {"client": str(next(iter(PEERS)))}
    return network


@pytest.mark.parametrize("owner", ["mcp-server", "mcp-oauth"])
def test_shared_migration_accepts_only_exact_existing_attachment(isolated_network, owner):
    isolated_network["Containers"]["id"] = {"Name": owner, "IPv4Address": f"{SERVER}/24"}
    assert validate_network(isolated_network, "existing-private", SERVER, PEERS, shared=True) == owner


def test_shared_requires_internal_network(network):
    with pytest.raises(ValueError, match="dedicated internal"):
        validate_network(network, "existing-private", SERVER, PEERS, shared=True)


def test_shared_rejects_unreserved_peer(isolated_network):
    isolated_network["IPAM"]["Config"][0]["AuxiliaryAddresses"] = {}
    with pytest.raises(ValueError, match="reserved"):
        validate_network(isolated_network, "existing-private", SERVER, PEERS, shared=True)


def test_shared_rejects_other_endpoints(isolated_network):
    isolated_network["Containers"]["id"] = {"Name": "other", "IPv4Address": "192.168.56.21/24"}
    with pytest.raises(ValueError, match="unexpected endpoint"):
        validate_network(isolated_network, "existing-private", SERVER, PEERS, shared=True)


def test_shared_overlay_keeps_bearer_server_separate():
    overlay = yaml.safe_load((ROOT / "docker" / "compose.private-mcp-shared.example.yml").read_text())
    bearer = overlay["services"]["mcp-server"]
    assert bearer["environment"]["MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_IPS"] == ""
    assert bearer["environment"]["MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP"] == ""
    assert bearer["environment"]["MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE"] == "readonly"
    assert "networks" not in bearer and "volumes" not in bearer
    shared = overlay["services"]["mcp-oauth"]
    assert shared["networks"]["private_mcp_macvlan"]["ipv4_address"].startswith(
        "${MCP_STREAMABLE_HTTP_TRUSTED_SERVER_IP:"
    )
    assert "ports" not in shared and "volumes" not in shared
    assert overlay["networks"]["private_mcp_macvlan"]["external"] is True


@pytest.mark.parametrize(("target", "expected"), [
    ("mcp-oauth", ["mcp-server", "mcp-oauth"]),
    ("mcp-server", ["mcp-oauth", "mcp-server"]),
])
def test_deploy_release_order_uses_real_shell_function(target, expected):
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    start = source.index("\ndeploy_services() {\n")
    end = source.index("\n# Independently reconstruct", start)
    function = source[start:end]
    script = """
set -euo pipefail
COMPOSE=fake-compose
PRIVATE_MCP_TARGET_OWNER="$1"
run_compose_up() { printf '%s\\n' "${@: -1}"; }
""" + function + """
deploy_services gateway mcp sshd
"""
    result = subprocess.run(
        ["bash", "-c", script, "--", target], capture_output=True,
        text=True, check=True, timeout=10,
    )
    assert result.stdout.splitlines()[-2:] == expected


@pytest.mark.parametrize(("plan", "expected_overlay", "rollback_overlay", "rollback_owner"), [
    ("mcp-server mcp-oauth", "compose.private-mcp-shared.example.yml",
     "compose.private-mcp.example.yml", "mcp-server"),
    ("mcp-oauth mcp-oauth", "compose.private-mcp-shared.example.yml",
     "compose.private-mcp-shared.example.yml", "mcp-oauth"),
    ("mcp-oauth mcp-server", "compose.private-mcp.example.yml", "", "none"),
])
@pytest.mark.parametrize("pins", [("-", "-"), ("sha256:" + "a" * 64, "registry.invalid/sshd@sha256:" + "b" * 64)])
def test_migration_rollback_preserves_attachment_or_reduces_privilege(
    plan, expected_overlay, rollback_overlay, rollback_owner, pins,
):
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    start = source.index('PRIVATE_MCP_NETWORK="${MCP_STREAMABLE_HTTP_MACVLAN_NETWORK:-}"')
    end = source.index('GATEWAY_REPO=', start)
    rollback_start = source.index('if [ "$SITE_MEDIA_FIRST_ATTACHMENT" = "true" ]; then')
    rollback_end = source.index('if ! deploy_services "$PREVIOUS_GATEWAY_IMAGE"', rollback_start)
    script = """
set -euo pipefail
ROOT=.
BASE_COMPOSE=fake-compose
COMPOSE=$BASE_COMPOSE
MCP_STREAMABLE_HTTP_MACVLAN_NETWORK=fixture
MCP_STREAMABLE_HTTP_TRUSTED_CLIENT_PROFILE=full
MOCK_PLAN="$1"
python3() { printf '%s\\n' "$MOCK_PLAN"; }
fake-compose() { :; }
log() { :; }
PREVIOUS_GATEWAY_IMAGE=old
PREVIOUS_MCP_IMAGE=old
PREVIOUS_SSHD_IMAGE=old
PREVIOUS_OVERLAY_IMAGE="$2"
PREVIOUS_OVERLAY_BASE="$3"
DEPLOY_OVERLAY_IMAGE=stale-image
DEPLOY_OVERLAY_BASE=stale-base
SITE_MEDIA_FIRST_ATTACHMENT=false
""" + source[start:end] + """
printf 'DEPLOY=%s\\n' "$COMPOSE"
""" + source[rollback_start:rollback_end] + """
printf 'ROLLBACK=%s\\nOWNER=%s\\n' "$COMPOSE" "$PRIVATE_MCP_TARGET_OWNER"
printf 'VERIFIER=%s|%s\\n' "$DEPLOY_OVERLAY_IMAGE" "$DEPLOY_OVERLAY_BASE"
"""
    result = subprocess.run(
        ["bash", "-c", script, "--", plan, *pins], capture_output=True,
        text=True, check=True, timeout=10,
    )
    expected_rollback = "fake-compose"
    if rollback_overlay:
        expected_rollback += f" -f docker/{rollback_overlay}"
    assert result.stdout.splitlines() == [
        f"DEPLOY=fake-compose -f docker/{expected_overlay}",
        f"ROLLBACK={expected_rollback}", f"OWNER={rollback_owner}",
        "VERIFIER=" + "|".join("" if pin == "-" else pin for pin in pins),
    ]


@pytest.fixture
def internal_default_ipam():
    # Real shape observed on Docker 26.1.5 after an internal macvlan
    # allocated the first usable address in IPAM, but not to its endpoint.
    network = {
        "Name": "existing-private", "Id": "a" * 64, "Driver": "macvlan",
        "Internal": True, "EnableIPv6": False, "Options": {"parent": "eth2"},
        "IPAM": {"Driver": "default", "Options": {}, "Config": [{
            "Subnet": "10.10.20.0/29", "Gateway": "10.10.20.1",
            "AuxiliaryAddresses": {"windows": "10.10.20.2"},
        }]},
        "Containers": {"b" * 64: {
            "Name": "mcp-oauth", "EndpointID": "c" * 64,
            "MacAddress": "02:42:0a:0a:14:03",
            "IPv4Address": "10.10.20.3/29", "IPv6Address": "",
        }},
    }
    return network, ipaddress.IPv4Address("10.10.20.3"), {ipaddress.IPv4Address("10.10.20.2")}


def test_internal_default_ipam_reservation_requires_exact_live_endpoint_proof(internal_default_ipam):
    network, server, peers = internal_default_ipam
    calls = []

    def probe(observed_network, container_id, endpoint, interface):
        calls.append((observed_network, container_id, endpoint, interface))

    assert validate_network(
        network, "existing-private", server, peers, shared=True, endpoint_probe=probe,
    ) == "mcp-oauth"
    assert calls == [(network, "b" * 64, network["Containers"]["b" * 64],
                      ipaddress.IPv4Interface("10.10.20.3/29"))]
    with pytest.raises(ValueError, match="endpoint.*proof"):
        validate_network(network, "existing-private", server, peers, shared=True)


@pytest.mark.parametrize("damage", [
    "external", "other_driver", "other_gateway", "extra_subnet", "ipv6", "no_parent",
    "unreserved_peer", "gateway_is_peer", "gateway_is_server", "empty", "wrong_owner",
    "foreign_endpoint", "prefix", "endpoint_ipv6",
])
def test_internal_reservation_never_waives_existing_security_fences(internal_default_ipam, damage):
    network, server, peers = internal_default_ipam
    item = network["IPAM"]["Config"][0]
    endpoint = network["Containers"]["b" * 64]
    if damage == "external":
        network["Internal"] = False
    elif damage == "other_driver":
        network["IPAM"]["Driver"] = "custom"
    elif damage == "other_gateway":
        item["Gateway"] = "10.10.20.4"
    elif damage == "extra_subnet":
        network["IPAM"]["Config"].append({"Subnet": "10.10.21.0/29"})
    elif damage == "ipv6":
        network["EnableIPv6"] = True
    elif damage == "no_parent":
        network["Options"] = {}
    elif damage == "unreserved_peer":
        item["AuxiliaryAddresses"] = {}
    elif damage == "gateway_is_peer":
        item["Gateway"] = "10.10.20.2"
    elif damage == "gateway_is_server":
        item["Gateway"] = "10.10.20.3"
    elif damage == "empty":
        network["Containers"] = {}
    elif damage == "wrong_owner":
        endpoint["Name"] = "mcp-server"
    elif damage == "foreign_endpoint":
        network["Containers"]["d" * 64] = {"Name": "foreign", "IPv4Address": "10.10.20.4/29"}
    elif damage == "prefix":
        endpoint["IPv4Address"] = "10.10.20.3/24"
    else:
        endpoint["IPv6Address"] = "fd00::3/64"
    with pytest.raises(ValueError):
        validate_network(
            network, "existing-private", server, peers, shared=True,
            endpoint_probe=lambda *_: pytest.fail("unsafe network reached endpoint probe"),
        )


@pytest.fixture
def endpoint_observation(internal_default_ipam):
    network, server, peers = internal_default_ipam
    attachment = {
        "NetworkID": network["Id"], "EndpointID": "c" * 64,
        "IPAddress": str(server), "IPPrefixLen": 29, "MacAddress": "02:42:0a:0a:14:03",
        "Gateway": "", "IPv6Gateway": "", "GlobalIPv6Address": "",
    }
    observed = ["b" * 64, "/mcp-oauth", True, "2026-12-10T19:07:19Z", {
        "existing-private": attachment,
    }]
    return network, server, peers, observed


@pytest.mark.parametrize("damage", [
    "none", "gateway", "missing_gateway", "ipv6_gateway", "wrong_endpoint",
    "wrong_mac", "wrong_network", "wrong_prefix", "not_running", "wrong_id",
    "no_receipt", "container_drift", "network_drift", "timeout",
])
def test_existing_endpoint_probe_is_bound_and_fails_closed(endpoint_observation, monkeypatch, damage):
    network, server, peers, observed = endpoint_observation
    attachment = observed[4]["existing-private"]
    if damage == "gateway":
        attachment["Gateway"] = "10.10.20.1"
    elif damage == "missing_gateway":
        attachment.pop("Gateway")
    elif damage == "ipv6_gateway":
        attachment["IPv6Gateway"] = "fd00::1"
    elif damage == "wrong_endpoint":
        attachment["EndpointID"] = "d" * 64
    elif damage == "wrong_mac":
        attachment["MacAddress"] = "02:42:0a:0a:14:04"
    elif damage == "wrong_network":
        attachment["NetworkID"] = "d" * 64
    elif damage == "wrong_prefix":
        attachment["IPPrefixLen"] = 24
    elif damage == "not_running":
        observed[2] = False
    elif damage == "wrong_id":
        observed[0] = "d" * 64
    calls = []

    def docker(argv, *, source=None):
        calls.append(argv)
        if argv[1:3] == ["container", "inspect"]:
            assert argv[-1] == "b" * 64
            assert source is None
            if len(calls) > 1 and damage == "container_drift":
                return json.dumps([*observed[:3], "changed", observed[4]])
            return json.dumps(observed)
        if argv[1] == "exec":
            assert argv[2:] == ["-i", "b" * 64, "python3", "-", "10.10.20.3/29",
                                "02:42:0a:0a:14:03"]
            assert source == (ROOT / "scripts" / "private_mcp_route_probe.py").read_text()
            if damage == "timeout":
                raise subprocess.TimeoutExpired(argv, 15)
            return "" if damage == "no_receipt" else "private MCP endpoint route proof: OK\n"
        assert argv == ["docker", "network", "inspect", "existing-private"]
        return json.dumps([{**network, "Id": "d" * 64}] if damage == "network_drift" else [network])

    monkeypatch.setattr(preflight, "_docker_output", docker)
    args = (network, "existing-private", server, peers)
    if damage == "none":
        assert validate_network(
            *args, shared=True, endpoint_probe=preflight._verify_existing_endpoint_route,
        ) == "mcp-oauth"
        assert len(calls) == 4
    else:
        with pytest.raises((ValueError, subprocess.TimeoutExpired)):
            validate_network(
                *args, shared=True, endpoint_probe=preflight._verify_existing_endpoint_route,
            )
        if damage not in {"no_receipt", "container_drift", "network_drift", "timeout"}:
            assert len(calls) == 1


_IPV4_ROUTES = (
    "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
    "eth0 00000000 010013AC 0003 0 0 0 00000000 0 0 0\n"
    "eth1 00140A0A 00000000 0001 0 0 0 F8FFFFFF 0 0 0\n"
    "eth0 000013AC 00000000 0001 0 0 0 0000FFFF 0 0 0\n"
    "eth2 004916AC 00000000 0001 0 0 0 00FFFFFF 0 0 0\n"
)
_IPV6_ROUTES = (
    "00000000000000000000000000000000 00 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 ffffffff 00000001 00000000 00200200 lo\n"
)


@pytest.mark.parametrize("damage", [
    "none", "default_private", "gateway_private", "nonconnected_private", "wrong_mask",
    "missing", "duplicate", "ipv6_private", "malformed",
])
def test_kernel_route_proof_qualifies_real_route_shape(damage):
    ipv4, ipv6 = _IPV4_ROUTES, _IPV6_ROUTES
    row = "eth1 00140A0A 00000000 0001 0 0 0 F8FFFFFF 0 0 0\n"
    if damage == "default_private":
        ipv4 += "eth1 00000000 01140A0A 0003 0 0 0 00000000 0 0 0\n"
    elif damage == "gateway_private":
        ipv4 = ipv4.replace(row, row.replace("00000000 0001", "01140A0A 0003"))
    elif damage == "nonconnected_private":
        ipv4 += row.replace("00140A0A", "00150A0A")
    elif damage == "wrong_mask":
        ipv4 = ipv4.replace("F8FFFFFF", "00FFFFFF")
    elif damage == "missing":
        ipv4 = ipv4.replace(row, "")
    elif damage == "duplicate":
        ipv4 += row
    elif damage == "ipv6_private":
        ipv6 = ipv6.replace(" lo", " eth1")
    elif damage == "malformed":
        ipv4 += "eth1 broken\n"
    if damage == "none":
        verify_routes(ipv4, ipv6, "eth1", ipaddress.IPv4Interface("10.10.20.3/29"))
    else:
        with pytest.raises(ValueError):
            verify_routes(ipv4, ipv6, "eth1", ipaddress.IPv4Interface("10.10.20.3/29"))
