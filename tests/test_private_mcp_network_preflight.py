"""Private MCP deployment retains its explicit static address and rejects conflicts."""

from __future__ import annotations

import ipaddress
from pathlib import Path

import pytest
import yaml

from scripts.private_mcp_network_preflight import (
    NETWORK_VERIFIED_ENV,
    PROFILE_ENV,
    private_address,
    resolve_private_client_profile,
    validate_network,
)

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


def test_deploy_preflight_precedes_replacement_and_rollback_retains_overlay():
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text()
    assert source.index("private_mcp_network_preflight.py") < source.index('docker pull "$GATEWAY_REPO:$DEPLOY_TAG"')
    assert source.count('-f docker/compose.private-mcp.example.yml') == 2
    rollback = source[source.index('if [ "$SITE_MEDIA_FIRST_ATTACHMENT" = "true" ]'): ]
    assert 'if [ -n "${PRIVATE_MCP_NETWORK:-}" ]' in rollback
    assert 'if [ "${SSH_TARGETS_OVERLAY_ENABLED:-false}" = "true" ]' in rollback
