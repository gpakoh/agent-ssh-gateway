"""Publication/qualification checks for the exact build-owned wheelhouse."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from examples.mcp_server import verifier_wheelhouse_image as image
from examples.mcp_server.verifier_wheelhouse import (
    ProjectWheelhouse,
    StagedWheelhouse,
    build_offline_install_plan,
    observe_wheel_index,
)

ROOT = Path(__file__).resolve().parents[1]
BASE = "192.168.1.103:3005/gpakoh/ssh-gateway-sshd@sha256:" + "a" * 64


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _artifact(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir(mode=0o700)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("demo.py", "VALUE = 'IMAGE_OK'\n")
        archive.writestr("demo-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n")
        archive.writestr("demo-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr("demo-1.0.dist-info/RECORD", "")
    payload = buffer.getvalue()
    wheel = stage / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(payload)
    content = f"demo==1.0 --hash=sha256:{_sha(payload)}\n".encode()
    staged = ProjectWheelhouse(
        StagedWheelhouse(stage, content, observe_wheel_index(stage, content, _sha(content))),
        "b" * 64, "c" * 64,
    )
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("actual uv executable required")
    monkeypatch.setattr(image, "UV", Path(uv).resolve())
    monkeypatch.setattr(image, "PYTHON", Path(sys.executable).resolve())
    identity = image._identity(staged, BASE)
    return wheel, staged, identity


def test_publish_moves_wheel_inodes_and_offline_install(tmp_path, monkeypatch):
    wheel, staged, identity = _artifact(tmp_path, monkeypatch)
    destination = tmp_path / "published"
    inode = wheel.stat().st_ino
    key = image._publish(staged, destination, identity)
    assert key == identity.key()
    assert not staged.artifact.root.exists()
    installed_wheel = destination / "wheels" / wheel.name
    assert installed_wheel.stat().st_ino == inode
    assert stat.S_IMODE(installed_wheel.stat().st_mode) == 0o444
    assert stat.S_IMODE(destination.stat().st_mode) == 0o555
    assert stat.S_IMODE((destination / "wheels").stat().st_mode) == 0o555
    assert not list(tmp_path.glob(".wheelhouse-publish-*"))
    # Ownership and kernel read-only image mounts are qualified separately
    # in the real Docker workflow. This fixture uses its own private root.
    monkeypatch.setattr(image, "_trusted", lambda *_args, **_kw: None)
    observed, observed_key, content = image.load_image(destination, BASE)
    assert observed == identity and observed_key == key
    assert content == staged.artifact.requirements
    scratch = tmp_path / "env"
    plan = build_offline_install_plan(
        uv=image.UV, python=image.PYTHON, wheelhouse=destination / "wheels",
        destination=scratch, content=content, identity=observed, expected_key=key,
    )
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": os.defpath, "HOME": str(home), "XDG_CACHE_HOME": str(home),
           "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never",
           "UV_CACHE_DIR": str(tmp_path / "cache")}
    for argv, data in [(plan.create_argv, None), (plan.install_argv, plan.requirements)]:
        result = subprocess.run(argv, env=env, input=data, capture_output=True, timeout=60, check=False)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
    result = subprocess.run([str(scratch / "bin/python3"), "-I", "-c", "import demo; print(demo.VALUE)"],
                            env=env, capture_output=True, timeout=10, check=False)
    assert result.returncode == 0 and result.stdout == b"IMAGE_OK\n"
    image._check_installed_graph(scratch, content, home)
    with pytest.raises(ValueError, match="distribution mismatch"):
        image._check_installed_graph(scratch, content.replace(b"demo==1.0", b"demo==2.0"), home)
    assert not (tmp_path / "cache").exists()
    assert installed_wheel.stat().st_ino == inode
    # Allow pytest's own non-root temporary directory cleanup.
    (destination / "wheels").chmod(0o700)
    destination.chmod(0o700)


@pytest.mark.parametrize("damage", ["base", "runtime", "installer", "key", "manifest", "wheel", "extra"])
def test_published_image_refuses_identity_or_content_drift(tmp_path, monkeypatch, damage):
    wheel, staged, identity = _artifact(tmp_path, monkeypatch)
    root = tmp_path / "published"
    image._publish(staged, root, identity)
    monkeypatch.setattr(image, "_trusted", lambda *_args, **_kw: None)
    try:
        base = BASE
        if damage == "base":
            base = BASE[:-64] + "d" * 64
        elif damage == "runtime":
            monkeypatch.setattr(image, "_runtime_digest", lambda: "d" * 64)
        elif damage == "installer":
            monkeypatch.setattr(image, "_file_sha", lambda _: "d" * 64)
        elif damage == "key":
            receipt = root / "receipt.json"
            record = json.loads(receipt.read_bytes())
            record["key"] = "d" * 64
            receipt.chmod(0o600)
            receipt.write_text(json.dumps(record))
        elif damage == "manifest":
            manifest = root / "requirements.txt"
            manifest.chmod(0o600)
            manifest.write_bytes(b"bad")
        elif damage == "wheel":
            target = root / "wheels" / wheel.name
            target.chmod(0o600)
            target.write_bytes(b"bad")
        else:
            root.chmod(0o700)
            (root / "unexpected").touch()
        with pytest.raises(ValueError):
            image.load_image(root, base)
    finally:
        root.chmod(0o700)
        (root / "wheels").chmod(0o700)


def test_publish_does_not_replace_existing_or_mismatched_artifact(tmp_path, monkeypatch):
    wheel, staged, identity = _artifact(tmp_path, monkeypatch)
    root = tmp_path / "published"
    root.mkdir()
    marker = root / "retain"
    marker.write_text("unchanged")
    with pytest.raises(ValueError, match="destination already exists"):
        image._publish(staged, root, identity)
    assert marker.read_text() == "unchanged" and wheel.is_file()
    with pytest.raises(ValueError, match="staged artifact identity mismatch"):
        image._publish(staged, tmp_path / "other", replace(identity, effective_inputs_sha256="d" * 64))
    assert wheel.is_file() and not (tmp_path / "other").exists()


@pytest.mark.parametrize("base", ["latest", "other/sshd@sha256:" + "a" * 64, BASE + "x"])
def test_only_fixed_digest_base_allowed(base):
    with pytest.raises(ValueError):
        image._base_digest(base)


def test_qualification_requires_real_nonroot_readonly_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(image.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="unprivileged"):
        image.qualify(tmp_path, BASE, tmp_path)
    monkeypatch.setattr(image.os, "geteuid", lambda: 1000)
    with pytest.raises(ValueError, match="read-only"):
        image.qualify(tmp_path, BASE, tmp_path)


def test_packaging_can_run_directly_from_a_pure_python_wheel(tmp_path):
    import packaging

    source = Path(packaging.__file__).parent
    wheel = tmp_path / "packaging-fixture-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path in source.rglob("*.py"):
            archive.write(path, str(Path("packaging") / path.relative_to(source)))
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c",
         "import sys; sys.path.insert(0,sys.argv[1]); "
         "from packaging.tags import sys_tags; from packaging.requirements import Requirement; "
         "assert list(sys_tags()); assert Requirement('demo==1').name=='demo'; "
         "import packaging; print(packaging.__file__)", str(wheel)],
        capture_output=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert str(wheel) in result.stdout.decode()


def test_installed_runtime_key_binds_graph_and_mode():
    graph = "a" * 64
    key = image.installed_runtime_key(graph)
    assert len(key) == 64 and key != graph
    assert key != image.installed_runtime_key("b" * 64)
    with pytest.raises(ValueError):
        image.installed_runtime_key("not-a-digest")


def test_installed_runtime_consumer_requires_real_readonly_nonroot(tmp_path, monkeypatch):
    monkeypatch.setattr(image.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="nonroot"):
        image.observe_installed_runtime(BASE, root=tmp_path, runtime=tmp_path)
    monkeypatch.setattr(image.os, "geteuid", lambda: 1000)
    with pytest.raises(ValueError, match="read-only"):
        image.observe_installed_runtime(BASE, root=tmp_path, runtime=tmp_path)


@pytest.mark.parametrize("damage", ["none", "graph", "key", "mode", "schema"])
def test_installed_runtime_receipt_exact_binding(damage):
    graph = "a" * 64
    record = image.installed_runtime_receipt(graph)
    if damage != "none":
        record[damage if damage != "graph" else "graph_key"] = "b" * 64
        with pytest.raises(ValueError, match="installed runtime receipt"):
            image.validate_installed_runtime_receipt(record, graph)
    else:
        assert image.validate_installed_runtime_receipt(record, graph) == record["key"]


def test_separate_qualification_workflow_never_deploys_or_publishes():
    path = ROOT / ".github/workflows/verifier-wheelhouse.yml"
    data = yaml.safe_load(path.read_text())
    triggers = data.get("on", data.get(True))
    assert set(triggers) == {"pull_request", "workflow_dispatch"}
    digest_input = triggers["workflow_dispatch"]["inputs"]["base_digest"]
    assert digest_input["required"] is True and "default" not in digest_input
    assert "scripts/qualify_verifier_base.py" in triggers["pull_request"]["paths"]
    job = data["jobs"]["qualify-wheelhouse"]
    assert job["container"]["volumes"] == [
        "ssh-gateway-deploy-state:/deploy/web-ssh-gateway-state:ro",
    ]
    assert job["env"]["BASE_DIGEST"] == "${{ inputs.base_digest || '' }}"
    assert "scripts.qualify_verifier_base" in job["steps"][1]["run"]
    script = job["steps"][1]["run"]
    assert "docker image inspect \"$base\"" in script
    assert "docker image inspect --format '{{.Id}}' \"$image\"" in script
    assert "--network none --read-only --cap-drop ALL" in script
    assert "--user mcpuser" in script
    assert "docker push" not in script and "docker compose" not in script
    assert "docker login" not in script
    assert "WHEELHOUSE_IMAGE_QUALIFICATION_PASS" in script
    assert "for consumer in 1 2; do" in script
    assert 'installed-runtime "$base"' in script
    assert "size=512m" in script
    assert script.index("INSTALLED_RUNTIME_CONSUMER_PASS") < script.index("WHEELHOUSE_IMAGE_QUALIFICATION_PASS")
    dockerfile = (ROOT / "docker/verifier-wheelhouse/Dockerfile").read_text()
    assert "FROM ${SSHD_BASE}" in dockerfile
    assert "timeout -k 10 1800" in dockerfile
    assert dockerfile.count("publish-installed") == 1
    assert dockerfile.index("publish /opt/mcp-wheelhouse-qualifier") < dockerfile.index("publish-installed")
    assert "COPY . " not in dockerfile
    ignored = (ROOT / "docker/verifier-wheelhouse/Dockerfile.dockerignore").read_text()
    assert ignored.splitlines()[0] == "**"
    assert "!uv.lock" in ignored and "!pyproject.toml" in ignored
