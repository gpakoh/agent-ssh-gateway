"""ComfyUI registration exposes only its existing configuration checkout."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from app.workspace.registry import load_registry
from scripts.check_gitea_only_registry_mount import compare_gitea_only_bindings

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
    expected = {
        "type": "bind",
        "source": CHECKOUT,
        "target": CHECKOUT,
        "read_only": False,
        "bind": {"create_host_path": False},
    }
    bound_services = set()
    for name, service in compose["services"].items():
        for mount in service.get("volumes", []):
            if "/media/confyui" in str(mount):
                assert mount == expected
                bound_services.add(name)
    assert bound_services == {"mcp-oauth", "sshd"}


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
