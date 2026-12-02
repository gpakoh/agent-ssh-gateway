"""Private MCP deployment retains its explicit static address and rejects conflicts."""

from __future__ import annotations

import ipaddress
import subprocess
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
def test_migration_rollback_preserves_attachment_or_reduces_privilege(
    plan, expected_overlay, rollback_overlay, rollback_owner,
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
SITE_MEDIA_FIRST_ATTACHMENT=false
""" + source[start:end] + """
printf 'DEPLOY=%s\\n' "$COMPOSE"
""" + source[rollback_start:rollback_end] + """
printf 'ROLLBACK=%s\\nOWNER=%s\\n' "$COMPOSE" "$PRIVATE_MCP_TARGET_OWNER"
"""
    result = subprocess.run(
        ["bash", "-c", script, "--", plan], capture_output=True,
        text=True, check=True, timeout=10,
    )
    expected_rollback = "fake-compose"
    if rollback_overlay:
        expected_rollback += f" -f docker/{rollback_overlay}"
    assert result.stdout.splitlines() == [
        f"DEPLOY=fake-compose -f docker/{expected_overlay}",
        f"ROLLBACK={expected_rollback}", f"OWNER={rollback_owner}",
    ]
