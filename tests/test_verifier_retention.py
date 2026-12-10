"""Read-only historical verifier discovery and exact cleanup handoff."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path

import pytest
import yaml

from examples.mcp_server import candidate_clone as clone
from examples.mcp_server import verifier_retention as retention
from examples.mcp_server.verifier_storage import verifier_project_root

_SOURCE = "source-project"
_HEAD = "a" * 40


@pytest.fixture
def inventory_fixture(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    candidates = workspace / ".mcp-candidate-clones"
    candidates.mkdir()
    (workspace / "source").mkdir()
    (config / "projects.yaml").write_text(yaml.safe_dump({
        "version": 1, "registry_root": str(workspace),
        "projects": {_SOURCE: {"root": "source", "type": "repository"}},
    }))
    runtime = tmp_path / "runtime-projects.yaml"
    runtime.write_text("version: 1\nprojects: {}\n")
    monkeypatch.setenv("MCP_RUNTIME_PROJECTS_PATH", str(runtime))
    journal = tmp_path / "journals"
    (journal / "candidate-cleanup").mkdir(parents=True)
    base = tmp_path / "verifier"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    # pytest scratch is below /tmp; production uses private, trusted ancestors.
    monkeypatch.setattr(retention, "_trusted_base", lambda path: path.lstat().st_dev)

    def create(branch="fix/one"):
        project_id = clone._project_id(_SOURCE, branch, "b" * 40)
        candidate = candidates / project_id
        root = Path(verifier_project_root(str(candidate)))
        root.mkdir(mode=0o700)
        (root / ".sync.lock").touch(mode=0o600)
        (root / ".venv").mkdir()
        (root / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (root / ".venv" / "payload").write_text("generated")
        (root / "cache" / "ruff").mkdir(parents=True)
        record = {
            "version": 1, "project_id": project_id, "source_project": _SOURCE,
            "branch": branch, "head": _HEAD, "preserved_ref": None,
            "registry_root": f".mcp-candidate-clones/{project_id}", "phase": "complete",
        }
        path, digest = clone._cleanup_tombstone_path(journal, project_id)
        clone._write_cleanup_tombstone(path, record)
        return candidate, root, path, record, digest

    def scan(**kwargs):
        return retention.inventory_verifier_retention(
            config_dir=config, journal_root=journal, source_project=_SOURCE, **kwargs,
        )

    return create, scan, runtime, base


def test_inventory_joins_exact_tombstones_without_writes_or_lock_admission(inventory_fixture):
    create, scan, _, _ = inventory_fixture
    candidate, root, path, record, digest = create()
    _, _, other_path, other_record, _ = create("fix/other")
    other_record["preserved_ref"] = "archive/exact-head"
    clone._write_cleanup_tombstone(other_path, other_record)
    before = path.read_bytes()
    lock = root / ".sync.lock"
    inode = lock.stat().st_ino
    with lock.open("rb") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = scan()
    assert result["scan_complete"] and not result["deletion_authorized"]
    assert not result["observation_atomic"]
    assert result["counts"] == {"review_candidate": 2}
    row = next(item for item in result["review_candidates"] if item["project_id"] == candidate.name)
    assert row == {
        "project_id": candidate.name, "expected_source_project": _SOURCE,
        "expected_branch": record["branch"], "expected_head_sha": _HEAD,
        "preserved_ref": None, "tombstone_id": digest, "generated_tree_count": 2,
    }
    assert {item["preserved_ref"] for item in result["review_candidates"]} == {None, "archive/exact-head"}
    assert path.read_bytes() == before and lock.stat().st_ino == inode
    assert (root / ".venv" / "payload").read_text() == "generated"
    assert not candidate.exists()


@pytest.mark.parametrize("damage", [
    "missing", "prepared", "foreign", "bad_head", "bad_root", "bad_branch",
    "bad_version", "missing_ref", "unsafe_ref", "abandon", "equivalent", "symlink",
    "fifo", "hardlink",
])
def test_inventory_excludes_unqualified_journal(inventory_fixture, damage):
    create, scan, _, _ = inventory_fixture
    _, root, path, record, _ = create()
    if damage == "missing":
        path.unlink()
    elif damage in {"symlink", "fifo", "hardlink"}:
        other = path.with_suffix(".other")
        path.rename(other)
        if damage == "symlink":
            path.symlink_to(other)
        elif damage == "fifo":
            os.mkfifo(path)
        else:
            os.link(other, path)
    else:
        changes = {
            "prepared": ("phase", "prepared"),
            "foreign": ("source_project", "other"),
            "bad_head": ("head", "abc"),
            "bad_root": ("registry_root", "outside"),
            "bad_branch": ("branch", "master"),
            "bad_version": ("version", True),
            "unsafe_ref": ("preserved_ref", "../outside"),
            "abandon": ("abandon_unmodified", True),
            "equivalent": ("equivalent_merge", {"tree_sha": _HEAD}),
        }
        if damage == "missing_ref":
            record.pop("preserved_ref")
        else:
            key, value = changes[damage]
            record[key] = value
        clone._write_cleanup_tombstone(path, record)
    result = scan()
    assert result["scan_complete"] and result["review_candidates"] == []
    assert result["counts"] == {"journal_missing" if damage == "missing" else "journal_unqualified": 1}
    assert (root / ".venv").exists()


@pytest.mark.parametrize("damage", ["physical", "runtime", "wrong_key", "symlink", "missing_lock", "empty"])
def test_inventory_keeps_active_and_unknown_roots_out_of_review(inventory_fixture, damage):
    create, scan, runtime, _ = inventory_fixture
    candidate, root, _, _, _ = create()
    if damage == "physical":
        candidate.mkdir()
    elif damage == "runtime":
        # A malformed or missing-root registry row must not appear absent.
        runtime.write_text(yaml.safe_dump({"projects": {candidate.name: None}}))
    elif damage == "wrong_key":
        root.rename(root.with_name(candidate.name + "-000000000000"))
    elif damage == "symlink":
        target = root.with_name("unrelated")
        root.rename(target)
        root.symlink_to(target, target_is_directory=True)
    elif damage == "missing_lock":
        (root / ".sync.lock").unlink()
    else:
        import shutil

        shutil.rmtree(root / ".venv")
        shutil.rmtree(root / "cache")
    result = scan()
    assert result["scan_complete"] and result["review_candidates"] == []
    reason = {
        "physical": "candidate_present_or_registered", "runtime": "candidate_present_or_registered",
        "wrong_key": "legacy_or_unknown_key", "symlink": "unsafe_or_unrecognized_root",
        "missing_lock": "unsafe_or_unrecognized_root", "empty": "no_generated_trees_observed",
    }[damage]
    assert result["counts"] == {reason: 1}


def test_pagination_is_deterministic_and_budget_exhaustion_exposes_no_queue(inventory_fixture):
    create, scan, _, _ = inventory_fixture
    expected = sorted(create("fix/" + name)[0].name for name in ("z", "a", "m"))
    first = scan(max_rows=1)
    assert first["review_candidates"][0]["project_id"] == expected[0]
    assert first["review_candidates_truncated"]
    second = scan(max_rows=2, after_project_id=first["next_after_project_id"])
    assert [row["project_id"] for row in second["review_candidates"]] == expected[1:]
    assert not second["review_candidates_truncated"] and second["next_after_project_id"] is None
    limited = scan(max_roots=1)
    assert not limited["scan_complete"] and limited["review_candidates"] == []
    assert limited["incomplete_reason"] == "root_budget_exhausted"
    assert not limited["deletion_authorized"]


def test_registry_changed_withholds_review_rows(inventory_fixture, monkeypatch):
    create, scan, _, _ = inventory_fixture
    candidate, _, _, _, _ = create()
    original = retention._registered_ids
    calls = []

    def changed(config):
        calls.append(True)
        return original(config) | ({candidate.name} if len(calls) == 2 else set())

    monkeypatch.setattr(retention, "_registered_ids", changed)
    result = scan()
    assert not result["scan_complete"] and result["incomplete_reason"] == "registry_changed"
    assert not result["review_candidates"]


@pytest.mark.parametrize("kwargs", [
    {"max_rows": 0}, {"max_rows": True}, {"max_roots": 10001}, {"after_project_id": "../bad"},
])
def test_invalid_inventory_options_fail_before_io(inventory_fixture, kwargs):
    _, scan, _, _ = inventory_fixture
    with pytest.raises(ValueError):
        scan(**kwargs)


def test_invalid_registry_fails_closed(inventory_fixture):
    create, scan, runtime, _ = inventory_fixture
    create()
    runtime.write_text(json.dumps({"projects": []}))
    result = scan()
    assert not result["scan_complete"] and not result["review_candidates"]
    assert not result["deletion_authorized"]
