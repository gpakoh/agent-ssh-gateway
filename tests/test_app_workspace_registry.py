"""Tests for app.workspace_registry — registry loader, path validation, file tree."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.workspace_policy import HiddenPathError, WorkspacePolicyError
from app.workspace_registry import (
    VENDOR_CACHE_PATTERNS,
    WorkspaceRegistry,
    load_registry,
    load_registry_roots,
    project_info,
    project_tree,
    reset_registry,
    workspace_list_projects,
)

# ── Fixtures ──────────────────────────────────────────────────────


@pytest.fixture
def registry_root(tmp_path):
    """Create a temporary filesystem with multiple projects."""
    root = tmp_path / "python"
    root.mkdir()

    proj = root / "web-ssh-gateway"
    proj.mkdir()
    (proj / "app").mkdir()
    (proj / "app" / "__init__.py").write_text("")
    (proj / "app" / "main.py").write_text("print('hello')")
    (proj / "tests").mkdir()
    (proj / "tests" / "test_app.py").write_text("")
    (proj / ".env").write_text("SECRET=abc")
    (proj / ".venv").mkdir()
    (proj / ".venv" / "lib").mkdir()
    (proj / "__pycache__").mkdir()
    (proj / "cache.pyc").write_text("")
    (proj / "README.md").write_text("# gateway")

    proj2 = root / "nod-gateway"
    proj2.mkdir()
    (proj2 / "master_server").mkdir()
    (proj2 / "gateway_client").mkdir()
    (proj2 / "README.md").write_text("# nod")

    proj3 = root / "quart-core"
    proj3.mkdir()
    (proj3 / "quart").mkdir()

    # Symlink escape setup
    escape = tmp_path / "escape"
    escape.mkdir()
    link = proj / "escape_link"
    link.symlink_to(escape, target_is_directory=True)

    return root


@pytest.fixture
def yaml_path(registry_root):
    """Create a projects.yaml pointing at the registry_root."""
    path = registry_root.parent / "projects.yaml"
    data = {
        "version": 1,
        "registry_root": str(registry_root),
        "projects": {
            "web-ssh-gateway": {
                "root": "web-ssh-gateway",
                "type": "fastapi",
                "description": "SSH gateway",
                "tags": ["gateway", "ssh"],
            },
            "nod-gateway": {
                "root": "nod-gateway",
                "type": "monorepo",
                "description": "NOD platform",
                "tags": ["nod"],
            },
            "quart-core": {
                "root": "quart-core",
                "type": "quart",
                "description": "Core framework",
                "tags": ["quart"],
            },
        },
    }
    path.write_text(yaml.dump(data), encoding="utf-8")
    return path


@pytest.fixture
def registry(registry_root, yaml_path):
    """Build a WorkspaceRegistry from the test projects.yaml."""
    reset_registry()
    return WorkspaceRegistry.load(
        str(yaml_path),
        allowed_roots=[registry_root],
    )


# ── YAML loader tests ─────────────────────────────────────────────


class TestLoadRegistry:
    def test_checked_in_registry_preserves_live_service_ids(self):
        """Source registry must retain entries already present in the live registry."""
        checked_in = Path(__file__).resolve().parents[1] / "projects.yaml"
        payload = yaml.safe_load(checked_in.read_text(encoding="utf-8"))
        projects = payload["projects"]
        expected = {
            "document-service": ("quart-platform/document-service", "unknown"),
            "mail-composer-edge": ("quart-platform/mail-composer-edge", "python-service"),
            "media-processing-service": (
                "quart-platform/media-processing-service",
                "python-service",
            ),
        }
        for project_id, (root, project_type) in expected.items():
            assert projects[project_id]["root"] == root
            assert projects[project_id]["parent"] == "quart-platform"
            assert projects[project_id]["type"] == project_type

    def test_checked_in_registry_covers_every_gitea_repo(self):
        """Every gpakoh/* repo on Gitea must be reachable from the gateway.

        Coverage is by registry entry (root or gitea_repo pin), not by
        requiring every entry to carry a pin: most entries resolve through
        their root checkout. This pins the two gaps found on 2026-12-24:
        minitube (new fork, no entry at all) and xloud-bitrix (no entry,
        while xloud/astra have one).
        """
        checked_in = Path(__file__).resolve().parents[1] / "projects.yaml"
        projects = yaml.safe_load(checked_in.read_text(encoding="utf-8"))["projects"]
        # (registry id, expected root, expected gitea_repo)
        expected = {
            "minitube": ("minitube", "gpakoh/minitube"),
            "xloud-bitrix": ("quart-platform/xloud-bitrix", "gpakoh/xloud-bitrix"),
            # Lowercase id is canonical (case/separator normalization resolves
            # the gitea_repo's exact-case name); the pin is what matters.
            "wififiles": ("WiFiFiles", "gpakoh/WiFiFiles"),
            "agent-ssh-gateway": ("web_ssh/web-ssh-gateway", "gpakoh/agent-ssh-gateway"),
        }
        for project_id, (root, repo) in expected.items():
            assert projects[project_id]["root"] == root, project_id
            assert projects[project_id]["gitea_repo"] == repo, project_id
        # The case-sensitive NOD_android pin and the ollama-manager pin
        # must stay explicit: deploy preflight compares them verbatim.
        assert projects["nod_android"]["gitea_repo"] == "gpakoh/NOD_android"
        assert projects["ollama-manager"]["gitea_repo"] == "gpakoh/ollama-manager"

    def test_load_valid_yaml(self, registry_root, yaml_path):
        projects, root = load_registry(str(yaml_path))
        assert "web-ssh-gateway" in projects
        assert "nod-gateway" in projects
        assert len(projects) == 3
        assert root == registry_root

    def test_load_includes_project_info(self, registry_root, yaml_path):
        projects, root = load_registry(str(yaml_path))
        info = projects["web-ssh-gateway"]
        assert info.type == "fastapi"
        assert info.description == "SSH gateway"
        assert info.tags == ["gateway", "ssh"]
        assert info.root.exists()
        assert root == registry_root

    def test_source_registry_exposes_explicit_case_sensitive_gitea_repo(self, registry_root, yaml_path):
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        data["projects"]["nod-gateway"]["gitea_repo"] = "gpakoh/NOD_gateway"
        yaml_path.write_text(yaml.safe_dump(data), encoding="utf-8")
        projects, _ = load_registry(yaml_path)
        assert projects["nod-gateway"].gitea_repo == "gpakoh/NOD_gateway"
        loaded = WorkspaceRegistry.load(yaml_path, allowed_roots=[registry_root])
        assert loaded.project_info("nod-gateway")["gitea_repo"] == "gpakoh/NOD_gateway"

    def test_load_missing_file_raises(self, tmp_path):
        with pytest.raises(WorkspacePolicyError, match="not found"):
            load_registry(str(tmp_path / "nonexistent.yaml"))

    def test_load_invalid_yaml_raises(self, tmp_path):
        p = tmp_path / "bad.yaml"
        p.write_text("not: valid: yaml: [", encoding="utf-8")
        with pytest.raises(WorkspacePolicyError, match="Registry file is not valid YAML"):
            load_registry(str(p))

    def test_load_not_a_directory(self, registry_root, yaml_path):
        p = registry_root / "README.md"
        p.write_text("")
        projects, root = load_registry(str(yaml_path))
        assert len(projects) == 3  # skipped README because not a mapping in projects
        assert root == registry_root

    def test_load_skips_project_without_root(self, registry_root, tmp_path):
        p = tmp_path / "bad.yaml"
        data = {
            "registry_root": str(registry_root),
            "projects": {"no-root": {"type": "unknown"}},
        }
        p.write_text(yaml.dump(data), encoding="utf-8")
        projects, root = load_registry(str(p))
        assert "no-root" not in projects
        assert root == registry_root

    def test_load_skips_nonexistent_root(self, registry_root, tmp_path):
        p = tmp_path / "bad.yaml"
        data = {
            "registry_root": str(registry_root),
            "projects": {"ghost": {"root": "does-not-exist"}},
        }
        p.write_text(yaml.dump(data), encoding="utf-8")
        projects, root = load_registry(str(p))
        assert "ghost" not in projects
        assert root == registry_root

    def test_oauth_env_recovers_named_root_from_stale_operator_registry(
        self, tmp_path, monkeypatch
    ):
        primary = tmp_path / "workspace"
        site_root = primary / "astra" / "sites"
        (site_root / "example").mkdir(parents=True)
        registry_path = tmp_path / "operator-projects.yaml"
        registry_path.write_text(
            yaml.safe_dump({
                "registry_root": str(primary),
                "projects": {
                    "example": {"root": "example", "root_selector": "astro-sites"}
                },
            }),
            encoding="utf-8",
        )
        monkeypatch.setenv("MCP_OAUTH_ASTRO_SITES_ROOT", str(site_root))

        assert load_registry_roots(registry_path)["astro-sites"] == site_root
        registry = WorkspaceRegistry.load(registry_path)
        assert registry.project_info("example")["root"] == str(site_root / "example")
        assert registry.project_info("example", display_root=True)["root"] == "astra/sites/example"
        projects, _ = load_registry(registry_path)
        assert projects["example"].root == site_root / "example"

    def test_oauth_env_rejects_stale_registry_conflicting_named_root(
        self, tmp_path, monkeypatch
    ):
        primary = tmp_path / "workspace"
        site_root = primary / "astra" / "sites"
        different_root = primary / "wrong"
        site_root.mkdir(parents=True)
        different_root.mkdir()
        registry_path = tmp_path / "operator-projects.yaml"
        registry_path.write_text(
            yaml.safe_dump({
                "registry_root": str(primary),
                "registry_roots": {"astro-sites": str(different_root)},
                "projects": {},
            }),
            encoding="utf-8",
        )
        monkeypatch.setenv("MCP_OAUTH_ASTRO_SITES_ROOT", str(site_root))
        with pytest.raises(WorkspacePolicyError, match="astro-sites.*mismatch"):
            load_registry_roots(registry_path)

    @pytest.mark.parametrize("root_kind", ["missing", "relative", "outside", "symlink"])
    def test_oauth_env_refuses_unprovisioned_or_unsafe_named_root(
        self, tmp_path, monkeypatch, root_kind
    ):
        primary = tmp_path / "workspace"
        primary.mkdir()
        registry_path = tmp_path / "operator-projects.yaml"
        registry_path.write_text(
            yaml.safe_dump({"registry_root": str(primary), "projects": {}}),
            encoding="utf-8",
        )
        if root_kind == "missing":
            value = str(primary / "absent")
        elif root_kind == "relative":
            value = "astra/sites"
        elif root_kind == "outside":
            outside = tmp_path / "outside"
            outside.mkdir()
            value = str(outside)
        else:
            real_dir = primary / "existing"
            real_dir.mkdir()
            link = primary / "linked-sites"
            link.symlink_to(real_dir, target_is_directory=True)
            value = str(link)
        monkeypatch.setenv("MCP_OAUTH_ASTRO_SITES_ROOT", value)
        with pytest.raises(WorkspacePolicyError, match="astro-sites"):
            load_registry_roots(registry_path)

    def test_loads_project_from_named_registry_root(self, tmp_path):
        primary = tmp_path / "workspace"
        astro_sites = tmp_path / "astro-sites"
        primary.mkdir()
        (astro_sites / "example").mkdir(parents=True)
        p = tmp_path / "projects.yaml"
        data = {
            "version": 1,
            "registry_root": str(primary),
            "registry_roots": {"astro-sites": str(astro_sites)},
            "projects": {
                "example": {
                    "root": "example",
                    "root_selector": "astro-sites",
                    "type": "astro-site",
                    "description": "XLOUD site",
                    "tags": ["astro"],
                }
            },
        }
        p.write_text(yaml.dump(data), encoding="utf-8")

        projects, root = load_registry(p)
        registry = WorkspaceRegistry.load(p)

        assert root == primary
        assert projects["example"].root == astro_sites / "example"
        assert registry.list_projects()[0]["root"] == "example"
        assert load_registry_roots(p) == {
            "default": primary,
            "astro-sites": astro_sites,
        }

    def test_named_registry_root_must_be_absolute(self, tmp_path):
        primary = tmp_path / "workspace"
        primary.mkdir()
        p = tmp_path / "projects.yaml"
        p.write_text(
            yaml.dump(
                {
                    "registry_root": str(primary),
                    "registry_roots": {"astro-sites": "../astro-sites"},
                    "projects": {},
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(WorkspacePolicyError, match="absolute paths"):
            load_registry(p)

    def test_named_registry_root_symlink_escape_fails_closed(self, tmp_path):
        primary = tmp_path / "workspace"
        astro_sites = tmp_path / "astro-sites"
        escape = tmp_path / "escape"
        primary.mkdir()
        astro_sites.mkdir()
        escape.mkdir()
        (astro_sites / "example").symlink_to(escape, target_is_directory=True)
        p = tmp_path / "projects.yaml"
        p.write_text(
            yaml.dump(
                {
                    "registry_root": str(primary),
                    "registry_roots": {"astro-sites": str(astro_sites)},
                    "projects": {
                        "example": {
                            "root": "example",
                            "root_selector": "astro-sites",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        with pytest.raises(WorkspacePolicyError, match="resolves outside registry root"):
            load_registry(p)


# ── list_projects tests ───────────────────────────────────────────


class TestListProjects:
    def test_returns_all_projects(self, registry):
        projects = registry.list_projects()
        assert isinstance(projects, list)
        assert len(projects) == 3
        ids = {p["project_id"] for p in projects}
        assert ids == {"web-ssh-gateway", "nod-gateway", "quart-core"}

    def test_summary_fields(self, registry):
        projects = registry.list_projects()
        web = next(p for p in projects if p["project_id"] == "web-ssh-gateway")
        assert web["type"] == "fastapi"
        assert web["description"] == "SSH gateway"
        assert web["tags"] == ["gateway", "ssh"]

    def test_summary_exposes_relative_root_and_parent_without_host_paths(self, tmp_path):
        registry_root = tmp_path / "python"
        registry_root.mkdir()
        (registry_root / "quart-platform" / "engineering-supervisor-service").mkdir(
            parents=True
        )
        yaml_path = tmp_path / "projects.yaml"
        yaml_path.write_text(
            yaml.dump(
                {
                    "version": 1,
                    "registry_root": str(registry_root),
                    "projects": {
                        "quart-platform": {
                            "root": "quart-platform",
                            "type": "platform",
                            "description": "Umbrella",
                            "tags": ["quart"],
                        },
                        "engineering-supervisor-service": {
                            "root": "quart-platform/engineering-supervisor-service",
                            "parent": "quart-platform",
                            "type": "supervisor-workspace",
                            "description": "Scoped supervisor audit target",
                            "tags": ["supervisor"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        projects = WorkspaceRegistry.load(yaml_path).list_projects()
        child = next(
            p for p in projects if p["project_id"] == "engineering-supervisor-service"
        )

        assert child["root"] == "quart-platform/engineering-supervisor-service"
        assert child["parent"] == "quart-platform"
        assert str(tmp_path) not in repr(projects)

    def test_sorted_order(self, registry):
        projects = registry.list_projects()
        ids = [p["project_id"] for p in projects]
        assert ids == sorted(ids)

    def test_empty_registry(self, registry_root):
        r = WorkspaceRegistry({}, [registry_root])
        assert r.list_projects() == []

    def test_empty_via_tool_function(self, registry):
        """Test that the module-level tool function works."""
        projects = workspace_list_projects(registry)
        assert len(projects) == 3


# ── project_info tests ────────────────────────────────────────────


class TestProjectInfo:
    def test_known_project(self, registry):
        info = registry.project_info("web-ssh-gateway")
        assert info["project_id"] == "web-ssh-gateway"
        assert info["type"] == "fastapi"
        assert "root" in info

    def test_root_is_string_path(self, registry):
        info = registry.project_info("web-ssh-gateway")
        root = Path(info["root"])
        assert root.exists()
        assert (root / "app").exists()

    def test_display_root_is_registry_relative(self, registry):
        info = registry.project_info("web-ssh-gateway", display_root=True)
        assert info["root"] == "web-ssh-gateway"
        assert not Path(info["root"]).is_absolute()

    def test_unknown_project_raises(self, registry):
        with pytest.raises(WorkspacePolicyError, match="Unknown project"):
            registry.project_info("nonexistent")

    def test_unknown_via_tool_function(self, registry):
        with pytest.raises(WorkspacePolicyError, match="Unknown project"):
            project_info("nonexistent", registry)


# ── project_tree tests ────────────────────────────────────────────


class TestProjectTree:
    def test_root_tree(self, registry, registry_root):
        tree = registry.project_tree("web-ssh-gateway")
        assert tree["type"] == "directory"
        assert tree["name"] == "web-ssh-gateway"
        assert tree["path"] == ""
        assert "children" in tree

    def test_children_visible(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        names = [c["name"] for c in tree["children"]]
        assert "app" in names
        assert "tests" in names
        assert "README.md" in names

    def test_subtree(self, registry):
        tree = registry.project_tree("web-ssh-gateway", "app")
        assert tree["type"] == "directory"
        assert tree["name"] == "app"
        assert tree["path"] == "app"
        children = [c["name"] for c in tree["children"]]
        assert "__init__.py" in children
        assert "main.py" in children

    def test_file_type(self, registry):
        tree = registry.project_tree("web-ssh-gateway", "app")
        main = next(c for c in tree["children"] if c["name"] == "main.py")
        assert main["type"] == "file"

    def test_empty_path_is_root(self, registry, registry_root):
        tree = registry.project_tree("web-ssh-gateway", "")
        assert tree["name"] == "web-ssh-gateway"

    def test_nonexistent_path_raises(self, registry):
        with pytest.raises(WorkspacePolicyError, match="does not exist"):
            registry.project_tree("web-ssh-gateway", "nonexistent_dir")

    def test_file_path_raises(self, registry):
        with pytest.raises(WorkspacePolicyError, match="not a directory"):
            registry.project_tree("web-ssh-gateway", "app/__init__.py")

    def test_unknown_project_raises(self, registry):
        with pytest.raises(WorkspacePolicyError, match="Unknown project"):
            registry.project_tree("nonexistent")

    def test_via_tool_function(self, registry):
        tree = project_tree("web-ssh-gateway", registry=registry)
        assert tree["name"] == "web-ssh-gateway"

    def test_default_depth_is_3(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        assert tree["type"] == "directory"
        assert tree["name"] == "web-ssh-gateway"

    def test_truncated_flag_default_false(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        assert "truncated" in tree
        assert tree["truncated"] is False

    def test_depth_zero_no_children(self, registry):
        tree = registry.project_tree("web-ssh-gateway", depth=0)
        assert "children" not in tree
        assert tree["truncated"] is False


# ── Secret / vendor filtering tests ───────────────────────────────


class TestSecretFiltering:
    def test_hides_env_file(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        names = [c["name"] for c in tree["children"]]
        assert ".env" not in names

    def test_hides_venv(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        names = [c["name"] for c in tree["children"]]
        assert ".venv" not in names

    def test_hides_pycache(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        names = [c["name"] for c in tree["children"]]
        assert "__pycache__" not in names

    def test_hides_pyc_file(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        names = [c["name"] for c in tree["children"]]
        assert "cache.pyc" not in names

    def test_normal_files_visible(self, registry):
        tree = registry.project_tree("web-ssh-gateway")
        names = [c["name"] for c in tree["children"]]
        assert "README.md" in names
        assert "app" in names
        assert "tests" in names

    def test_secret_path_read_still_blocked_by_policy(self, registry, registry_root):
        # The policy blocks read of .env even if tree hides it
        with pytest.raises(HiddenPathError):
            registry._policy.validate_read("web-ssh-gateway", ".env")


# ── Path validation tests ─────────────────────────────────────────


class TestPathValidation:
    def test_traversal_dotdot_raises(self, registry):
        with pytest.raises(WorkspacePolicyError):
            registry.project_tree("web-ssh-gateway", "../nod-gateway")

    def test_traversal_encoded_raises(self, registry):
        with pytest.raises(WorkspacePolicyError):
            registry.project_tree("web-ssh-gateway", "app/../../nod-gateway")

    def test_unknown_project_raises_on_info(self, registry):
        with pytest.raises(WorkspacePolicyError, match="Unknown project"):
            registry.project_info("does-not-exist")

    def test_unknown_project_raises_on_tree(self, registry):
        with pytest.raises(WorkspacePolicyError, match="Unknown project"):
            registry.project_tree("does-not-exist")


# ── Edge cases ────────────────────────────────────────────────────


class TestEdgeCases:
    def test_project_not_in_registry(self, registry):
        with pytest.raises(WorkspacePolicyError, match="Unknown project"):
            registry.project_info("")

    def test_contains_operator(self, registry):
        assert "web-ssh-gateway" in registry
        assert "nonexistent" not in registry

    def test_len(self, registry):
        assert len(registry) == 3

    def test_empty_allowed_roots(self, registry_root):
        r = WorkspaceRegistry({}, [registry_root])
        assert len(r) == 0

    def test_symlink_escape_in_tree(self, registry):
        with pytest.raises(WorkspacePolicyError):
            registry.project_tree("web-ssh-gateway", "escape_link")


# ── Regression: load() without allowed_roots ──────────────────────


class TestLoadWithoutAllowedRoots:
    """Regression: WorkspaceRegistry.load() must use YAML registry_root,
    not the parent folder of projects.yaml, as the default allowed root."""

    def test_outside_yaml_parent_accessible(self, tmp_path):
        """Projects outside the yaml parent directory but inside
        registry_root must be accessible without explicit allowed_roots."""
        # Layout:
        #   config/projects.yaml  (registry_root = /tmp/xxx/python)
        #   python/web-ssh-gateway/
        #   python/nod-gateway/
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        python_dir = tmp_path / "python"
        python_dir.mkdir()

        for name in ("web-ssh-gateway", "nod-gateway"):
            (python_dir / name).mkdir()
            (python_dir / name / "README.md").write_text(f"# {name}")

        yaml_path = config_dir / "projects.yaml"
        data = {
            "version": 1,
            "registry_root": str(python_dir),
            "projects": {
                "web-ssh-gateway": {
                    "root": "web-ssh-gateway",
                    "type": "fastapi",
                    "description": "",
                    "tags": [],
                },
                "nod-gateway": {
                    "root": "nod-gateway",
                    "type": "monorepo",
                    "description": "",
                    "tags": [],
                },
            },
        }
        yaml_path.write_text(yaml.dump(data), encoding="utf-8")

        reset_registry()
        registry = WorkspaceRegistry.load(str(yaml_path))
        # Both must be accessible even though yaml is in config/ subdir
        projects = registry.list_projects()
        assert len(projects) == 2

        for pid in ("web-ssh-gateway", "nod-gateway"):
            info = registry.project_info(pid)
            assert Path(info["root"]).exists()
            tree = registry.project_tree(pid)
            assert tree["type"] == "directory"


# ── Static patterns ───────────────────────────────────────────────


class TestVendorCachePatterns:
    def test_known_patterns_exist(self):
        assert ".git" in VENDOR_CACHE_PATTERNS
        assert "__pycache__" in VENDOR_CACHE_PATTERNS
        assert ".venv" in VENDOR_CACHE_PATTERNS
        assert "node_modules" in VENDOR_CACHE_PATTERNS

    def test_patterns_cover_cache_dirs(self):
        cache_dirs = {".mypy_cache", ".pytest_cache", ".ruff_cache", ".benchmarks"}
        for d in cache_dirs:
            assert d in VENDOR_CACHE_PATTERNS, f"{d} missing from patterns"


# ── Parent-child relationship tests ──────────────────────────────


def test_parent_child_relationship(tmp_path):
    """quart-core and kojo-bot-service have parent=quart-platform."""
    root = tmp_path / "python"
    root.mkdir()

    (root / "quart-platform").mkdir()
    (root / "quart-platform" / "quart-core").mkdir()
    (root / "quart-platform" / "kojo-bot-service").mkdir()

    yaml_content = {
        "version": 1,
        "registry_root": str(root),
        "projects": {
            "quart-platform": {
                "root": "quart-platform",
                "type": "platform",
                "description": "Umbrella",
                "tags": ["quart"],
            },
            "quart-core": {
                "root": "quart-platform/quart-core",
                "parent": "quart-platform",
                "type": "service",
                "description": "Core",
                "tags": ["quart"],
            },
            "kojo-bot-service": {
                "root": "quart-platform/kojo-bot-service",
                "parent": "quart-platform",
                "type": "service",
                "description": "Bot",
                "tags": ["bot"],
            },
        },
    }
    yaml_path = tmp_path / "projects.yaml"
    yaml_path.write_text(yaml.dump(yaml_content))

    projects, reg_root = load_registry(yaml_path)

    assert projects["quart-platform"].parent is None
    assert projects["quart-core"].parent == "quart-platform"
    assert projects["kojo-bot-service"].parent == "quart-platform"


# ── T2.4: deterministic registry root (REST == MCP) ────────────────


class TestResolveRegistryRoot:
    """REST and MCP must resolve the workspace registry from the same
    deterministic root. Previously REST fell back to Path.cwd() while MCP
    resolved <repo>/projects.yaml — two processes launched from different
    directories loaded different registries, so apply_patch answered
    PROJECT_NOT_FOUND for a project MCP workspace tools could see."""

    def test_env_var_wins(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        from app.workspace.registry import resolve_registry_root

        monkeypatch.setenv("WORKSPACE_REGISTRY_ROOT", str(tmp_path))
        assert resolve_registry_root() == tmp_path.resolve()

    def test_prefers_repo_root_projects_yaml_over_cwd(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from app.workspace.registry import resolve_registry_root

        monkeypatch.delenv("WORKSPACE_REGISTRY_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)  # cwd has no projects.yaml
        repo_root = Path(__file__).resolve().parents[1]
        assert (repo_root / "projects.yaml").exists()
        assert resolve_registry_root() == repo_root

    def test_fails_closed_when_repo_registry_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        import app.workspace.registry as registry_module
        from app.workspace.registry import resolve_registry_root

        monkeypatch.delenv("WORKSPACE_REGISTRY_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        repo_root = Path(registry_module.__file__).resolve().parent.parent.parent
        expected_registry = repo_root / "projects.yaml"
        original_exists = Path.exists

        def exists_without_repo_registry(path: Path) -> bool:
            if path == expected_registry:
                return False
            return original_exists(path)

        monkeypatch.setattr(Path, "exists", exists_without_repo_registry)

        with pytest.raises(WorkspacePolicyError, match="Cannot determine workspace registry root"):
            resolve_registry_root()

    def test_registry_from_resolved_root_contains_web_ssh_gateway(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """The project apply_patch resolves must be visible after startup
        pins the root the same way the MCP server does. Uses a self-contained
        workspace: CI clones the repo under its own directory name, so the
        absolute paths in the checked-in projects.yaml don't exist there and
        the registry would be empty."""
        from app.workspace.registry import (
            get_registry,
            resolve_registry_root,
            set_registry_root,
        )

        (tmp_path / "web-ssh-gateway").mkdir()
        (tmp_path / "projects.yaml").write_text(
            yaml.dump(
                {
                    "version": 1,
                    "registry_root": ".",
                    "projects": {
                        "web-ssh-gateway": {"root": "web-ssh-gateway", "type": "fastapi"},
                    },
                }
            )
        )
        monkeypatch.setenv("WORKSPACE_REGISTRY_ROOT", str(tmp_path))
        import app.workspace.registry as registry_module

        prev_root = registry_module._registry_root
        try:
            set_registry_root(resolve_registry_root())
            reset_registry()
            registry = get_registry()
            assert "web-ssh-gateway" in registry
            root = registry._policy._resolve_project_root("web-ssh-gateway")
            assert root.exists()
        finally:
            registry_module._registry_root = prev_root
            reset_registry()
