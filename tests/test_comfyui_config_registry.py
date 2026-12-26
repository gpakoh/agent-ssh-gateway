"""ComfyUI registration exposes only its existing configuration checkout."""

import io
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from app.workspace.registry import load_registry
from scripts.check_gitea_only_registry_mount import compare_gitea_only_bindings, main

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "comfyui-config"
CHECKOUT = "/media/confyui/Docker"
REPO = "gpakoh/comfyui-config"


def _registry():
    return yaml.safe_load((ROOT / "projects.yaml").read_text(encoding="utf-8"))


def _encode(document):
    return yaml.safe_dump(document).encode("utf-8")


def test_reviewed_registry_maps_exact_checkout_and_repo():
    registry = _registry()
    assert registry["registry_roots"][PROJECT] == CHECKOUT
    entry = registry["projects"][PROJECT]
    assert entry["root_selector"] == PROJECT
    assert entry["root"] == "."
    assert entry["gitea_repo"] == REPO
    assert entry["type"] == "docker"
    assert "parent" not in entry


def test_only_project_write_planes_mount_exact_config():
    compose = yaml.safe_load(
        (ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    )
    assert CHECKOUT not in str(compose)
    assert "MCP_COMFYUI_CONFIG_ROOT" not in str(compose)
    overlay = yaml.safe_load(
        (ROOT / "docker" / "compose.comfyui-config.example.yml").read_text(
            encoding="utf-8"
        )
    )
    root = "${MCP_COMFYUI_CONFIG_ROOT:?set the existing ComfyUI config checkout}"
    expected = {
        "type": "bind",
        "source": root,
        "target": root,
        "read_only": False,
        "bind": {"create_host_path": False},
    }
    assert set(overlay["services"]) == {"mcp-oauth", "sshd"}
    for service in overlay["services"].values():
        assert service == {"volumes": [expected]}


def test_static_registry_loads_exact_named_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("MCP_OAUTH_ASTRO_SITES_ROOT", raising=False)
    monkeypatch.delenv("MCP_RUNTIME_PROJECTS_PATH", raising=False)
    monkeypatch.delenv("MCP_SUPERVISOR_JOURNAL_ROOT", raising=False)
    primary = tmp_path / "workspace"
    primary.mkdir()
    external = tmp_path / "confyui"
    external.mkdir()
    checkout = external / "Docker"
    checkout.mkdir()
    (external / "models").mkdir()
    document = {
        "version": 1,
        "registry_root": str(primary),
        "registry_roots": {PROJECT: str(checkout)},
        "projects": {PROJECT: deepcopy(_registry()["projects"][PROJECT])},
    }
    path = tmp_path / "projects.yaml"
    path.write_bytes(_encode(document))
    projects, _ = load_registry(path)
    assert set(projects) == {PROJECT}
    assert projects[PROJECT].root == checkout.resolve()
    assert projects[PROJECT].gitea_repo == REPO
    checkout.rmdir()
    projects, _ = load_registry(path)
    assert PROJECT not in projects


@pytest.mark.parametrize(
    "change",
    ["missing_selector", "wrong_selector", "wrong_relative", "wrong_named_root",
     "missing_named_root", "wrong_repo", "missing_project", "wrong_parent"],
)
def test_deploy_refuses_stale_or_redirected_checkout(change):
    source = _registry()
    mounted = deepcopy(source)
    entry = mounted["projects"][PROJECT]
    if change == "missing_selector":
        entry.pop("root_selector")
    elif change == "wrong_selector":
        entry["root_selector"] = "default"
    elif change == "wrong_relative":
        entry["root"] = "../models"
    elif change == "wrong_named_root":
        mounted["registry_roots"][PROJECT] = "/media/confyui"
    elif change == "missing_named_root":
        mounted["registry_roots"].pop(PROJECT)
    elif change == "wrong_repo":
        entry["gitea_repo"] = "gpakoh/other"
    elif change == "missing_project":
        mounted["projects"].pop(PROJECT)
    elif change == "wrong_parent":
        entry["parent"] = "agent-ssh-gateway"
    assert compare_gitea_only_bindings(_encode(source), _encode(mounted)) == [PROJECT]


def test_deploy_accepts_exact_binding_and_unrelated_operator_metadata():
    source = _registry()
    mounted = deepcopy(source)
    mounted["projects"][PROJECT]["description"] = "operator note"
    assert compare_gitea_only_bindings(_encode(source), _encode(mounted)) == []


@pytest.mark.parametrize("root,expected", [(CHECKOUT, 0), ("/srv/wrong", 3), ("relative", 3)])
def test_overlay_root_matches_reviewed_registry(root, expected, tmp_path, monkeypatch, capsys):
    data = _encode(_registry())
    mounted = tmp_path / "registry.yaml"
    mounted.write_bytes(data)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert main(["--mounted", str(mounted), "--comfyui-config-root", root]) == expected
    if expected:
        output = capsys.readouterr().err
        assert "REGISTRY_CONFIG_DRIFT" in output
        assert root not in output


@pytest.mark.parametrize(
    "env,expected,enabled",
    [
        ({}, 0, False),
        ({"COMFYUI_CONFIG_OVERLAY_ENABLED": "false"}, 0, False),
        ({"COMFYUI_CONFIG_OVERLAY_ENABLED": "true", "MCP_COMFYUI_CONFIG_ROOT": CHECKOUT}, 0, True),
        ({"COMFYUI_CONFIG_OVERLAY_ENABLED": "true"}, 1, False),
        ({"COMFYUI_CONFIG_OVERLAY_ENABLED": "true", "MCP_COMFYUI_CONFIG_ROOT": "relative"}, 1, False),
        ({"COMFYUI_CONFIG_OVERLAY_ENABLED": "true", "MCP_COMFYUI_CONFIG_ROOT": CHECKOUT,
          "COMPOSE": "docker compose -f other.yml"}, 1, False),
        ({"COMFYUI_CONFIG_OVERLAY_ENABLED": "maybe"}, 1, False),
    ],
)
def test_deploy_selects_overlay_only_on_valid_explicit_opt_in(env, expected, enabled):
    source = (ROOT / "scripts" / "deploy-from-registry.sh").read_text(encoding="utf-8")
    start = source.index('BASE_COMPOSE="docker compose')
    end = source.index('SITE_MEDIA_OVERLAY_ENABLED=', start)
    script = (
        "set -euo pipefail\nROOT=/tmp\n" + source[start:end]
        + 'printf "%s\\n" "$BASE_COMPOSE" "${COMFYUI_REGISTRY_ARGS[@]}"\n'
    )
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=5
    )
    assert result.returncode == expected, result.stderr
    if not expected:
        assert ("-f docker/compose.comfyui-config.example.yml" in result.stdout) == enabled
        assert ("--comfyui-config-root" in result.stdout) == enabled
        if enabled:
            assert CHECKOUT in result.stdout
