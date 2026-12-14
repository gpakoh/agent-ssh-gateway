"""Exact source and backend admission for the offline editable image."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import tarfile
from pathlib import Path

import pytest
import yaml

from examples.mcp_server import verifier_editable_image as editable
from examples.mcp_server import verifier_wheelhouse_image as image

ROOT = Path(__file__).resolve().parents[1]


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _archive(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, value in entries:
            entry = tarfile.TarInfo(name)
            if value is None:
                entry.type = tarfile.DIRTYPE
                archive.addfile(entry)
            elif isinstance(value, tarfile.TarInfo):
                archive.addfile(value)
            else:
                entry.size = len(value)
                archive.addfile(entry, io.BytesIO(value))
    stream.seek(0)
    return stream


def _files():
    return [(name, name.encode()) for name in sorted(
        editable._FILES | {"app/__init__.py", *editable.TYPE_TARGETS}
    )]


def test_extract_exact_source_and_detect_tracked_change(tmp_path):
    project = tmp_path / "source"
    entries = [("app", None), ("tests", None), *_files()]
    before = editable.extract_source(_archive(entries), project)
    assert before == {name: _sha(data) for name, data in _files()}
    editable._source_unchanged(project, before)
    (project / "app/build_info.py").write_bytes(b"changed")
    with pytest.raises(ValueError, match="modified tracked source"):
        editable._source_unchanged(project, before)


@pytest.mark.parametrize("name", ["../outside", "/absolute", "tests/unrelated.py",
                                 "app/../escape", ".git/config", "app/.hidden",
                                 "app/back\\slash", "app/control\x01name"])
def test_extract_refuses_unapproved_paths(tmp_path, name):
    with pytest.raises(ValueError):
        editable.extract_source(_archive([*_files(), (name, b"bad")]), tmp_path / "source")
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE])
def test_extract_refuses_nonregular_entries(tmp_path, kind):
    item = tarfile.TarInfo("app/unsafe")
    item.type = kind
    item.linkname = "/outside"
    with pytest.raises(ValueError):
        editable.extract_source(_archive([*_files(), (item.name, item)]), tmp_path / "source")


@pytest.mark.parametrize("damage", ["duplicate", "missing", "byte_budget", "entry_budget"])
def test_extract_rejects_incomplete_ambiguous_or_unbounded_source(tmp_path, monkeypatch, damage):
    entries = _files()
    if damage == "duplicate":
        entries.append(entries[0])
    elif damage == "missing":
        entries.pop()
    elif damage == "byte_budget":
        monkeypatch.setattr(editable, "_MAX_SOURCE_BYTES", 1)
    else:
        monkeypatch.setattr(editable, "_MAX_SOURCE_ENTRIES", 1)
    with pytest.raises(ValueError):
        editable.extract_source(_archive(entries), tmp_path / "source")


def test_build_metadata_accepts_exact_gateway_and_rejects_override(tmp_path):
    (tmp_path / "pyproject.toml").write_bytes((ROOT / "pyproject.toml").read_bytes())
    version = editable._build_metadata(tmp_path)
    assert version
    (tmp_path / "setup.py").touch()
    with pytest.raises(ValueError, match="build override"):
        editable._build_metadata(tmp_path)
    (tmp_path / "setup.py").unlink()
    content = (tmp_path / "pyproject.toml").read_text()
    (tmp_path / "pyproject.toml").write_text(content.replace("setuptools>=68.0", "setuptools"))
    with pytest.raises(ValueError, match="build-system"):
        editable._build_metadata(tmp_path)


@pytest.mark.parametrize("damage", ["none", "manifest", "wheel", "additional", "badname"])
def test_separate_build_artifact_integrity(tmp_path, monkeypatch, damage):
    root = tmp_path / "artifact"
    root.mkdir()
    wheels = root / "wheels"
    wheels.mkdir()
    payload = b"fixture wheel bytes"
    pin = f"setuptools==84.2.1 --hash=sha256:{_sha(payload)}\n".encode()
    monkeypatch.setattr(editable, "BUILD_PIN", pin)
    # Real image authority and readonly mount are proven by the Docker gate.
    monkeypatch.setattr(image, "_trusted", lambda *_args, **_kw: None)
    (root / "requirements.txt").write_bytes(pin)
    wheel = wheels / "setuptools-84.2.1-py3-none-any.whl"
    wheel.write_bytes(payload)
    if damage == "manifest":
        (root / "requirements.txt").write_bytes(b"bad")
    elif damage == "wheel":
        wheel.write_bytes(b"bad")
    elif damage == "additional":
        (wheels / "extra.whl").touch()
    elif damage == "badname":
        wheel.rename(wheels / "setuptools-84.2.1-other.whl")
    if damage == "none":
        index = editable.read_build_artifact(root)
        key = editable.editable_key("a" * 64, index)
        assert len(key) == 64
        assert key != editable.editable_key("b" * 64, index)
        assert key != editable.editable_key("a" * 64, "c" * 64)
    else:
        with pytest.raises(ValueError):
            editable.read_build_artifact(root)


def test_build_pin_matches_reviewed_image_input():
    path = ROOT / "docker/verifier-wheelhouse/build-requirements.txt"
    assert path.read_bytes() == editable.BUILD_PIN


def test_editable_image_gate_is_offline_exact_source_and_isolated():
    data = yaml.safe_load((ROOT / ".github/workflows/verifier-wheelhouse.yml").read_text())
    script = data["jobs"]["qualify-wheelhouse"]["steps"][1]["run"]
    assert 'git archive --format=tar "$GITHUB_SHA"' in script
    assert "--rm -i --network none --read-only --cap-drop ALL" in script
    assert '--entrypoint /usr/bin/python3 "$image" -B -m examples.mcp_server.verifier_editable_image "$base"' in script
    assert "tests/__init__.py tests/conftest.py" in script
    assert script.index("verifier_editable_image") < script.index("WHEELHOUSE_IMAGE_QUALIFICATION_PASS")
    dockerfile = (ROOT / "docker/verifier-wheelhouse/Dockerfile").read_text()
    assert "--no-cache-dir --no-deps --only-binary=:all: --require-hashes" in dockerfile
    assert "COPY --chmod=0444 examples/mcp_server/verifier_editable_image.py" in dockerfile
    assert dockerfile.index("publish /opt/mcp-wheelhouse-qualifier") < dockerfile.index("chmod go-w")
    assert dockerfile.index("download \\") < dockerfile.index("chmod go-w")
    assert 'printf \'%s\\n\' "$SSHD_BASE" > base-reference' in dockerfile
    assert "chmod 0444 base-reference" in dockerfile
    assert "COPY app" not in dockerfile
    assert "COPY tests" not in dockerfile


@pytest.mark.parametrize("install_project", [True, False])
def test_install_modes_keep_exact_runtime_graph(tmp_path, monkeypatch, install_project):
    """Dependency-only mode must not open the editable backend or install source."""
    from types import SimpleNamespace

    project = tmp_path / "project"
    project.mkdir(mode=0o700)
    destination = tmp_path / "env"
    root = tmp_path / "artifact"
    root.mkdir()
    build_root = tmp_path / "backend"
    build_root.mkdir()
    (root / "receipt.json").write_text('{"lock_sha256":"lock"}')
    calls = []
    observed = [["fastapi==1"], ["agent-ssh-gateway==2", "fastapi==1"]]
    monkeypatch.setattr(editable.os, "geteuid", lambda: tmp_path.stat().st_uid)
    def artifact_mount(path):
        if not install_project:
            assert path == root
        return SimpleNamespace(f_flag=editable.os.ST_RDONLY)

    monkeypatch.setattr(editable.os, "statvfs", artifact_mount)
    identity = SimpleNamespace(effective_inputs_sha256="inputs")
    monkeypatch.setattr(image, "load_image", lambda *_a: (identity, "a" * 64, b"fastapi==1 --hash=sha256:unused\n"))
    monkeypatch.setattr(image, "_inputs", lambda _p: ("inputs", "lock"))

    def backend(_path):
        calls.append("backend")
        assert install_project
        return "b" * 64

    def metadata(_path):
        calls.append("metadata")
        assert install_project
        return "2"

    def run(argv, **kwargs):
        calls.append(tuple(argv))
        assert kwargs["check"] is True

    def distribution(*_a):
        return observed.pop(0)

    def verify(*_a, import_package=True):
        calls.append("editable-verified")
        assert install_project and not import_package

    monkeypatch.setattr(editable, "_build_metadata", metadata)
    monkeypatch.setattr(editable, "read_build_artifact", backend)
    monkeypatch.setattr(editable, "build_offline_install_plan", lambda **_kw: SimpleNamespace(
        create_argv=("uv", "venv"), install_argv=("uv", "pip", "install", "--require-hashes"),
        requirements=b"locked",
    ))
    monkeypatch.setattr(editable.subprocess, "run", run)
    monkeypatch.setattr(editable, "_distribution_set", distribution)
    monkeypatch.setattr(editable, "_verify_editable", verify)
    key, env = editable.install_project_environment(
        project, destination, tmp_path, base="unused", root=root,
        build_root=build_root, install_project=install_project,
    )
    assert key == (editable.editable_key("a" * 64, "b" * 64) if install_project else "a" * 64)
    assert env["UV_PROJECT_ENVIRONMENT"] == str(destination)
    assert ("backend" in calls) is install_project
    assert ("metadata" in calls) is install_project
    assert ("editable-verified" in calls) is install_project
    commands = [c for c in calls if isinstance(c, tuple)]
    assert sum("--editable" in c for c in commands) == int(install_project)
    assert len(observed) == (0 if install_project else 1)
    assert commands[-1][1:3] == ("pip", "check")
    assert not Path(env["UV_CACHE_DIR"]).exists()


def test_read_only_checkout_restores_original_modes_on_failure(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("actual nonroot permission check")
    project = tmp_path / "source"
    project.mkdir(mode=0o700)
    nested = project / "app"
    nested.mkdir(mode=0o700)
    content = nested / "module.py"
    content.write_bytes(b"pass\n")
    content.chmod(0o600)
    paths = (project, nested, content)
    before = [stat.S_IMODE(path.stat().st_mode) for path in paths]
    with pytest.raises(RuntimeError, match="intentional"):
        with editable._read_only_checkout(project):
            assert all(not os.access(path, os.W_OK) for path in paths)
            with pytest.raises(PermissionError):
                content.write_bytes(b"changed")
            with pytest.raises(PermissionError):
                (nested / "new.py").touch()
            raise RuntimeError("intentional")
    assert [stat.S_IMODE(path.stat().st_mode) for path in paths] == before
    assert content.read_bytes() == b"pass\n"
    assert not (nested / "new.py").exists()


@pytest.mark.parametrize("damage", ["none", "graph", "uv_env", "python_version", "corrupt", "base_mismatch"])
def test_candidate_bootstrap_matches_baked_graph_before_install(tmp_path, monkeypatch, damage):
    project = tmp_path / "source"
    project.mkdir(mode=0o700)
    for name in ("pyproject.toml", "uv.lock"):
        (project / name).write_bytes((ROOT / name).read_bytes())
    baked = image._inputs(project)
    for name in tuple(os.environ):
        if name.startswith("UV_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(editable.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(editable, "_baked_image_inputs", lambda _path: baked)
    root = tmp_path / "artifact"
    root.mkdir()
    (root / "receipt.json").write_text(
        '{"identity":{"base_image_sha256":"' + "b" * 64 + '"}}'
    )
    monkeypatch.setattr(image, "_trusted", lambda _path: None)
    baked_base = next(
        line.removeprefix("ARG SSHD_BASE=") for line in
        (ROOT / "docker/verifier-wheelhouse/Dockerfile").read_text().splitlines()
        if line.startswith("ARG SSHD_BASE=")
    ).split("@sha256:")[0] + "@sha256:" + ("c" if damage == "base_mismatch" else "b") * 64
    monkeypatch.setattr(editable, "_read_baked_base_reference", lambda _path: baked_base)
    if damage == "graph":
        with (project / "pyproject.toml").open("a") as stream:
            stream.write("\n# changed inputs\n")
    elif damage == "uv_env":
        monkeypatch.setenv("UV_PYTHON", "3.11")
    elif damage == "python_version":
        (project / ".python-version").write_text("3.11\n")
    calls = []

    def install(source, destination, scratch, **kwargs):
        calls.append(destination)
        assert source == project and destination == project / ".venv"
        assert scratch == tmp_path and kwargs["install_project"]
        assert kwargs["base"].endswith("@sha256:" + "b" * 64)
        if damage == "corrupt":
            raise ValueError("artifact failed integrity")
        return "a" * 64, {}

    monkeypatch.setattr(editable, "install_project_environment", install)
    if damage in {"graph", "uv_env", "python_version"}:
        with pytest.raises(editable.GraphNotAdmitted):
            editable.bootstrap_candidate_environment(project, root=root)
        assert not calls
    elif damage == "base_mismatch":
        with pytest.raises(editable.CandidateBootstrapFailure) as caught:
            editable.bootstrap_candidate_environment(project, root=root)
        assert caught.value.stage == "artifact_receipt"
        assert not calls
    elif damage == "corrupt":
        with pytest.raises(editable.CandidateBootstrapFailure) as caught:
            editable.bootstrap_candidate_environment(project, root=root)
        assert caught.value.stage == "offline_install"
        assert str(caught.value.__cause__) == "artifact failed integrity"
        assert calls == [project / ".venv"]
    else:
        key, env = editable.bootstrap_candidate_environment(project, root=root)
        assert key == "a" * 64
        assert env["UV_NO_SYNC"] == env["UV_OFFLINE"] == "1"
        assert calls == [project / ".venv"]


@pytest.mark.parametrize("damage", ["none", "missing_newline", "multiple_lines", "wrong_base", "writable_mount"])
def test_baked_base_reference_is_bounded_and_validated(tmp_path, monkeypatch, damage):
    from types import SimpleNamespace

    base = next(
        line.removeprefix("ARG SSHD_BASE=") for line in
        (ROOT / "docker/verifier-wheelhouse/Dockerfile").read_text().splitlines()
        if line.startswith("ARG SSHD_BASE=")
    )
    content = (base + "\n").encode()
    if damage == "missing_newline":
        content = content.rstrip()
    elif damage == "multiple_lines":
        content += b"other\n"
    elif damage == "wrong_base":
        content = b"example.invalid/verifier@sha256:" + b"a" * 64 + b"\n"
    path = tmp_path / "base-reference"
    path.write_bytes(content)
    monkeypatch.setattr(image, "_trusted", lambda observed: None if observed == path else pytest.fail("wrong input"))
    monkeypatch.setattr(editable.os, "statvfs", lambda _p: SimpleNamespace(
        f_flag=0 if damage == "writable_mount" else editable.os.ST_RDONLY,
    ))
    if damage == "none":
        assert editable._read_baked_base_reference(tmp_path) == base
    else:
        with pytest.raises(ValueError):
            editable._read_baked_base_reference(tmp_path)


@pytest.mark.parametrize("stage", ["image_inputs", "artifact_receipt", "offline_install"])
def test_candidate_bootstrap_preserves_fixed_failure_stage(tmp_path, monkeypatch, capsys, stage):
    secret = "untrusted diagnostic /private/secret"
    def fail(_project):
        raise editable.CandidateBootstrapFailure(stage) from ValueError(secret)

    monkeypatch.setattr(editable, "bootstrap_candidate_environment", fail)
    assert editable.candidate_bootstrap_main([str(tmp_path)]) == 90
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"WHEELHOUSE_CANDIDATE_BOOTSTRAP_FAILED stage={stage} reason=unknown\n"
    assert secret not in captured.err


def test_candidate_bootstrap_fixed_image_metadata_reason(tmp_path, monkeypatch, capsys):
    def fail(_project):
        with editable._bootstrap_stage("image_inputs"):
            raise ValueError("untrusted image input metadata")

    monkeypatch.setattr(editable, "bootstrap_candidate_environment", fail)
    assert editable.candidate_bootstrap_main([str(tmp_path)]) == 90
    assert capsys.readouterr().err == (
        "WHEELHOUSE_CANDIDATE_BOOTSTRAP_FAILED stage=image_inputs reason=input_metadata\n"
    )


@pytest.mark.parametrize("damage", ["none", "writable_input", "runner_mode_0606", "wrong_owner", "symlink", "mutable_mount"])
def test_baked_image_input_authority_is_checked_not_mocked(monkeypatch, damage):
    from types import SimpleNamespace

    qualifier = Path("/opt/mcp-wheelhouse-qualifier")
    directories = {qualifier, *qualifier.parents}
    files = {qualifier / "pyproject.toml", qualifier / "uv.lock"}
    observed = []

    def info(path):
        assert path in directories | files
        mode = (stat.S_IFDIR | 0o755) if path in directories else (stat.S_IFREG | 0o644)
        uid = 0
        if path == qualifier / "uv.lock":
            if damage == "writable_input":
                mode |= 0o020
            elif damage == "runner_mode_0606":
                mode = stat.S_IFREG | 0o606
            elif damage == "wrong_owner":
                uid = 1000
            elif damage == "symlink":
                mode = stat.S_IFLNK | 0o777
        return SimpleNamespace(st_mode=mode, st_uid=uid)

    monkeypatch.setattr(Path, "lstat", info)
    monkeypatch.setattr(Path, "resolve", lambda path, **_kw: path)
    monkeypatch.setattr(editable.os, "statvfs", lambda _path: SimpleNamespace(
        f_flag=0 if damage == "mutable_mount" else editable.os.ST_RDONLY,
    ))

    def inputs(path):
        observed.append(path)
        return ("a" * 64, "b" * 64)

    monkeypatch.setattr(image, "_inputs", inputs)
    if damage == "none":
        assert editable._baked_image_inputs(qualifier) == ("a" * 64, "b" * 64)
        assert observed == [qualifier]
    else:
        with pytest.raises(ValueError):
            editable._baked_image_inputs(qualifier)
        assert not observed


@pytest.mark.parametrize("outcome", ["match", "mismatch", "corrupt", "install_failure"])
def test_candidate_bootstrap_exit_contract(monkeypatch, capsys, tmp_path, outcome):
    import subprocess

    def bootstrap(project):
        assert project == tmp_path
        if outcome == "mismatch":
            raise editable.GraphNotAdmitted("different graph")
        if outcome == "corrupt":
            raise ValueError("broken artifact")
        if outcome == "install_failure":
            raise subprocess.CalledProcessError(3, ["uv", "pip", "install"])
        return "a" * 64, {}

    monkeypatch.setattr(editable, "bootstrap_candidate_environment", bootstrap)
    rc = editable.candidate_bootstrap_main([str(tmp_path)])
    assert rc == {"match": 0, "mismatch": 3, "corrupt": 90, "install_failure": 90}[outcome]
    captured = capsys.readouterr()
    assert captured.out == ("WHEELHOUSE_CANDIDATE_BOOTSTRAP key=" + "a" * 64 + "\n" if outcome == "match" else "")
    assert captured.err == ("WHEELHOUSE_CANDIDATE_BOOTSTRAP_FAILED stage=unknown reason=unknown\n" if rc == 90 else "")


def test_installed_qualification_runs_only_checks_with_private_source(monkeypatch, capsys, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("actual nonroot permission check")
    runtime = tmp_path / "immutable-runtime"
    runtime.mkdir()
    content = b"demo==1.0 --hash=sha256:unused\n"
    calls = []

    def observe(base, *, project):
        assert base == "fixture-base"
        assert not (project / ".venv").exists()
        return "a" * 64, runtime, content

    def run(argv, *, cwd, env, check, timeout):
        assert argv[0] == str(runtime / "bin/python3")
        assert argv[1:3] == ["-B", "-m"]
        assert not os.access(cwd, os.W_OK)
        assert not (cwd / ".venv").exists()
        assert check and timeout == 120
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert Path(env["HOME"]).is_relative_to(cwd.parent)
        assert not any(name.startswith("UV_") for name in env)
        calls.append(argv[3])

    monkeypatch.setattr(image, "observe_installed_runtime", observe)
    monkeypatch.setattr(image, "_check_installed_graph", lambda *_args: None)
    monkeypatch.setattr(editable.subprocess, "run", run)
    monkeypatch.setattr(editable, "install_project_environment",
                        lambda *_a, **_kw: pytest.fail("unexpected installation"))
    editable.qualify_installed(_archive(_files()), "fixture-base")
    assert calls == ["pytest", "mypy"]
    assert "installations=0 copied_dependency_envs=0" in capsys.readouterr().out


def test_distribution_set_actual_empty_venv_is_empty_list(tmp_path):
    import shutil
    import subprocess
    import sys

    uv = shutil.which("uv")
    assert uv is not None
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "UV_OFFLINE": "1",
           "UV_NO_CACHE": "1", "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never"}
    destination = tmp_path / "empty"
    subprocess.run([uv, "venv", "--offline", "--no-cache", "--no-config",
                    "--python", sys.executable, str(destination)],
                   cwd=tmp_path, env=env, check=True, timeout=30)
    assert editable._distribution_set(destination / "bin/python3", env, tmp_path) == []


def test_private_overlay_key_separates_installed_graph_and_backend():
    key = editable.private_overlay_key("a" * 64, "b" * 64)
    assert len(key) == 64
    assert key != editable.editable_key("a" * 64, "b" * 64)
    assert key != editable.private_overlay_key("c" * 64, "b" * 64)
    assert key != editable.private_overlay_key("a" * 64, "c" * 64)
    with pytest.raises(ValueError):
        editable.private_overlay_key("bad", "b" * 64)


@pytest.mark.parametrize("damage", ["none", "copied-dependency", "foreign-project", "extra-dist", "missing-dist"])
def test_private_overlay_distribution_origins(tmp_path, monkeypatch, damage):
    import json

    shared = tmp_path / "shared"
    private = tmp_path / "private"
    content = b"demo==1.0 --hash=sha256:unused\n"
    rows = [["demo==1.0", str(shared)], [f"{editable.PROJECT}==2", str(private)]]
    if damage == "copied-dependency":
        rows[0][1] = str(private)
    elif damage == "foreign-project":
        rows[1][1] = str(shared)
    elif damage == "extra-dist":
        rows.append(["other==1", str(private)])
    elif damage == "missing-dist":
        rows.pop(0)
    monkeypatch.setattr(editable.subprocess, "check_output",
                        lambda *_a, **_kw: json.dumps(sorted(rows)).encode())
    if damage == "none":
        editable._verify_overlay_graph(tmp_path / "python", private, shared, content, "2", {}, tmp_path)
    else:
        with pytest.raises(ValueError, match="distribution origin mismatch"):
            editable._verify_overlay_graph(tmp_path / "python", private, shared, content, "2", {}, tmp_path)


def test_private_overlay_budget_counts_symlink_not_shared_target(tmp_path, monkeypatch):
    destination = tmp_path / "overlay"
    destination.mkdir()
    shared = tmp_path / "shared"
    shared.write_bytes(b"x" * (64 * 1024))
    (destination / "link").symlink_to(shared)
    expected = destination.lstat().st_blocks * 512 + (destination / "link").lstat().st_blocks * 512
    assert editable._overlay_allocated(destination) == expected
    monkeypatch.setattr(editable, "_MAX_PRIVATE_OVERLAY_BYTES", expected)
    (destination / "private-copy").write_bytes(b"x" * 8192)
    with pytest.raises(ValueError, match="allocation budget"):
        editable._overlay_allocated(destination)


def test_private_overlay_requires_nonroot_readonly_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(editable.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="nonroot"):
        editable.install_private_overlay(tmp_path / "project", tmp_path, base="unused", build_root=tmp_path)
    monkeypatch.setattr(editable.os, "geteuid", lambda: 1000)
    with pytest.raises(ValueError, match="read-only"):
        editable.install_private_overlay(tmp_path / "project", tmp_path, base="unused", build_root=tmp_path)


def test_private_overlay_launchers_preserve_real_console_entrypoints(tmp_path):
    import shlex
    import subprocess
    import sys

    destination = tmp_path / "overlay with spaces"
    bin_dir = destination / "bin"
    bin_dir.mkdir(parents=True)
    # Use the already installed test interpreter, not a second dependency
    # environment. Native image qualification exercises the real overlay.
    python = bin_dir / "python3"
    python.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    python.chmod(0o700)
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    editable._write_overlay_launchers(destination, Path(sys.prefix), env, tmp_path)
    for name in ("pytest", "mypy"):
        output = subprocess.check_output([str(bin_dir / name), "--version"], env=env,
                                         cwd=tmp_path, timeout=30, text=True)
        assert name in output.lower()
    assert {path.name for path in bin_dir.iterdir()} == {"python3", "pytest", "mypy"}


def test_private_overlay_refuses_entrypoint_drift(tmp_path, monkeypatch):
    monkeypatch.setattr(editable.subprocess, "check_output",
                        lambda *_a, **_kw: b'{"pytest":["other:main"],"mypy":["mypy.__main__:console_entry"]}')
    with pytest.raises(ValueError, match="console entry point mismatch"):
        editable._write_overlay_launchers(tmp_path / "private", tmp_path / "shared", {}, tmp_path)
    assert not (tmp_path / "private").exists()


@pytest.mark.parametrize("outcome", ["match", "mismatch", "corrupt"])
def test_private_overlay_candidate_entrypoint_is_fail_closed(tmp_path, monkeypatch, capsys, outcome):
    calls = []

    def bootstrap(project, *, private_overlay):
        calls.append(project)
        assert private_overlay
        if outcome == "mismatch":
            raise editable.GraphNotAdmitted("graph mismatch")
        if outcome == "corrupt":
            raise editable.CandidateBootstrapFailure("private_overlay") from ValueError("private diagnostic")
        return "a" * 64, {"UV_NO_SYNC": "1"}

    monkeypatch.setattr(editable, "bootstrap_candidate_environment", bootstrap)
    assert editable.candidate_bootstrap_main(["--private-overlay", str(tmp_path)]) == {
        "match": 0, "mismatch": 3, "corrupt": 90,
    }[outcome]
    assert calls == [tmp_path]
    captured = capsys.readouterr()
    if outcome == "match":
        assert captured.out == "PRIVATE_OVERLAY_CANDIDATE_BOOTSTRAP key=" + "a" * 64 + "\n"
    else:
        assert captured.out == ""
    if outcome == "corrupt":
        assert captured.err == "WHEELHOUSE_CANDIDATE_BOOTSTRAP_FAILED stage=private_overlay reason=unknown\n"


@pytest.mark.parametrize("case", ["match", "mismatch", "writable", "corrupt", "root"])
def test_overlay_base_pin_verified_before_graph_admission(tmp_path, monkeypatch, capsys, case):
    from types import SimpleNamespace

    expected = "registry.invalid/sshd@sha256:" + "a" * 64
    monkeypatch.setattr(editable.os, "geteuid", lambda: 0 if case == "root" else 1000)
    monkeypatch.setattr(editable, "_read_baked_base_reference",
                        lambda _path: expected if case != "mismatch" else "other")
    monkeypatch.setattr(editable.os, "statvfs",
                        lambda _path: SimpleNamespace(f_flag=0 if case == "writable" else os.ST_RDONLY))
    calls = []

    def trusted(path, **kwargs):
        calls.append(path)
        if case == "corrupt":
            raise ValueError("private diagnostic")

    monkeypatch.setattr(image, "_trusted", trusted)
    monkeypatch.setattr(image, "INSTALLED_ROOT", tmp_path)
    assert editable.candidate_bootstrap_main(["--verify-overlay-base", expected]) == (0 if case == "match" else 90)
    captured = capsys.readouterr()
    assert captured.out == ""
    if case == "match":
        assert calls == [tmp_path, tmp_path / "receipt.json"]
        assert captured.err == ""
    else:
        assert captured.err == "PRIVATE_OVERLAY_BASE_PIN_FAILED\n"


def test_private_overlay_workflow_reuses_same_image_without_new_pool():
    data = yaml.safe_load((ROOT / ".github/workflows/verifier-wheelhouse.yml").read_text())
    script = data["jobs"]["qualify-wheelhouse"]["steps"][1]["run"]
    assert 'private-overlay "$base"' in script
    assert 'candidate-overlay "$base" "$image"' in script
    assert "PRIVATE_OVERLAY_CONSUMER_PASS" in script
    dockerfile = (ROOT / "docker/verifier-wheelhouse/Dockerfile").read_text()
    assert dockerfile.index("publish-installed") < dockerfile.index("COPY --chmod=0444 examples/mcp_server/candidate_verifier.py")
    assert script.index("PRIVATE_OVERLAY_CONSUMER_PASS") < script.index("WHEELHOUSE_IMAGE_QUALIFICATION_PASS")
    assert "--network none --read-only --cap-drop ALL" in script
    assert script.count("for consumer in 1 2; do") == 2


def test_editable_install_refuses_root_or_mutable_image(tmp_path, monkeypatch):
    monkeypatch.setattr(editable.os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="nonroot"):
        editable.install_project_environment(tmp_path / "project", tmp_path / "env", tmp_path,
                                  base="unused", install_project=True, root=tmp_path, build_root=tmp_path)
    monkeypatch.setattr(editable.os, "geteuid", lambda: 1000)
    with pytest.raises(ValueError, match="read-only"):
        editable.install_project_environment(tmp_path / "project", tmp_path / "env", tmp_path,
                                  base="unused", install_project=True, root=tmp_path, build_root=tmp_path)
