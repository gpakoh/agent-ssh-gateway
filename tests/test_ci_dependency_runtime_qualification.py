"""Local guard regressions; native CI separately qualifies actual glibc runtime."""
import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from scripts import qualify_ci_dependency_runtime as q


@pytest.fixture(autouse=True)
def private_fixture_modes(tmp_path):
    # The verifier's shared checkout umask differs from the disposable
    # producer's explicit 022. Exercise the latter, not relaxed modes.
    previous = os.umask(0o022)
    tmp_path.chmod(0o700)
    try:
        yield
    finally:
        os.umask(previous)


def _archive(entries: list[tuple[str, bytes | None]]) -> io.BytesIO:
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w") as archive:
        for name, content in entries:
            member = tarfile.TarInfo(name)
            if content is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "/outside"
                archive.addfile(member)
            else:
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
    result.seek(0)
    return result


def test_source_scope_exact(tmp_path):
    entries = [(name, b"fixture") for name in sorted(q.SOURCE_FILES)]
    entries.append(("app/__init__.py", b""))
    q.extract_source(_archive(entries), tmp_path)
    assert (tmp_path / "uv.lock").read_bytes() == b"fixture"
    assert (tmp_path / "app" / "__init__.py").is_file()


@pytest.mark.parametrize("name", ["../outside", "/etc/passwd", "app/../outside",
                                  "app//file", ".", "other.txt", "tests/unapproved.py"])
def test_source_escape_and_unknown_paths_refused(tmp_path, name):
    with pytest.raises(ValueError):
        q.extract_source(_archive([(name, b"x")]), tmp_path)


def test_source_link_refused(tmp_path):
    with pytest.raises(ValueError, match="special entry"):
        q.extract_source(_archive([("app/link", None)]), tmp_path)


def test_duplicate_source_entry_refused(tmp_path):
    with pytest.raises(ValueError, match="unsafe source archive"):
        q.extract_source(_archive([("uv.lock", b"x"), ("uv.lock", b"y")]), tmp_path)


def test_incomplete_source_refused(tmp_path):
    with pytest.raises(ValueError, match="incomplete"):
        q.extract_source(_archive([("uv.lock", b"x")]), tmp_path)


def test_source_byte_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(q, "MAX_SOURCE_BYTES", 1)
    with pytest.raises(ValueError, match="budget"):
        q.extract_source(_archive([("uv.lock", b"xx")]), tmp_path)


def test_runtime_snapshot_detects_same_size_mutation_and_inode_replacement(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    module = runtime / "module.py"
    module.write_bytes(b"x=1")
    module.chmod(0o600)
    before = q.runtime_snapshot(runtime, owner=os.geteuid())
    assert q.runtime_snapshot(runtime, owner=os.geteuid()) == before
    module.write_bytes(b"x=2")
    assert q.runtime_snapshot(runtime, owner=os.geteuid()) != before
    module.write_bytes(b"x=1")
    replacement = runtime / "replacement"
    replacement.write_bytes(b"x=1")
    replacement.chmod(0o600)
    replacement.replace(module)
    assert q.runtime_snapshot(runtime, owner=os.geteuid()) != before


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "writable", "fifo"])
def test_runtime_unsafe_entries_refused(tmp_path, kind):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    path = runtime / "entry"
    if kind == "symlink":
        path.symlink_to(outside)
    elif kind == "hardlink":
        os.link(outside, path)
    elif kind == "writable":
        path.touch()
        path.chmod(0o666)
    else:
        os.mkfifo(path)
    with pytest.raises(ValueError):
        q.runtime_snapshot(runtime, owner=os.geteuid())
    assert outside.read_bytes() == b"keep"


def test_only_exact_resolved_immutable_interpreter_link_admitted(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    bin_dir = runtime / "bin"
    bin_dir.mkdir()
    bin_dir.chmod(0o700)
    interpreter = tmp_path / "real-python"
    interpreter.write_bytes(b"fixture")
    interpreter.chmod(0o717)
    alias = tmp_path / "nominal-python"
    alias.symlink_to(interpreter)
    (bin_dir / "python").symlink_to(interpreter)
    monkeypatch.setattr(q.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    real_stat = Path.stat
    def same_root_device(path, *args, **kwargs):
        if path == Path("/"):
            return SimpleNamespace(st_dev=real_stat(interpreter).st_dev)
        return real_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", same_root_device)
    snapshot = q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=alias)
    assert snapshot["entries"] == 3
    assert interpreter.stat().st_mode & 0o777 == 0o717
    (bin_dir / "python").unlink()
    wrong = tmp_path / "different-python"
    wrong.write_bytes(b"fixture")
    wrong.chmod(0o755)
    (bin_dir / "python").symlink_to(wrong)
    with pytest.raises(ValueError, match="bin/python"):
        q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=alias)


def test_interpreter_mount_must_be_read_only(tmp_path):
    interpreter = tmp_path / "python"
    interpreter.write_bytes(b"fixture")
    interpreter.chmod(0o755)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    with pytest.raises(ValueError, match="not an immutable"):
        q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=interpreter)


def test_interpreter_on_other_device_refused(tmp_path, monkeypatch):
    from types import SimpleNamespace

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o700)
    interpreter = tmp_path / "python"
    interpreter.write_bytes(b"fixture")
    interpreter.chmod(0o717)
    monkeypatch.setattr(q.os, "statvfs", lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    real_stat = Path.stat
    def other_root_device(path, *args, **kwargs):
        if path == Path("/"):
            return SimpleNamespace(st_dev=real_stat(interpreter).st_dev + 1)
        return real_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", other_root_device)
    with pytest.raises(ValueError, match="not an immutable"):
        q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=interpreter)


@pytest.mark.parametrize("error,accepted", [(30, True), (13, True), (1, True),
                                               (26, False), (17, False)])
def test_base_write_probe_distinguishes_denial_from_busy_or_exists(tmp_path, monkeypatch,
                                                                  error, accepted):
    import errno
    import pathlib
    from types import SimpleNamespace

    interpreter = tmp_path / "python"
    interpreter.write_bytes(b"fixture")
    real_stat = Path.stat

    def same_root_device(path, *args, **kwargs):
        if path == Path("/"):
            return SimpleNamespace(st_dev=real_stat(tmp_path).st_dev)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", same_root_device)
    calls = []

    def denied(path, flags, mode):
        calls.append((path, flags, mode))
        raise OSError(error, "fixture denial")

    fake_os = SimpleNamespace(
        statvfs=lambda _: SimpleNamespace(f_flag=os.ST_RDONLY),
        ST_RDONLY=os.ST_RDONLY, open=denied, O_WRONLY=os.O_WRONLY,
        O_CREAT=os.O_CREAT, O_EXCL=os.O_EXCL, O_NOFOLLOW=os.O_NOFOLLOW,
    )
    scope = {"os": fake_os, "pathlib": pathlib, "errno": errno,
             "sys": SimpleNamespace(executable=str(interpreter))}
    if accepted:
        exec(q.BASE_WRITE_PROBE, scope)
    else:
        with pytest.raises(AssertionError):
            exec(q.BASE_WRITE_PROBE, scope)
    assert calls == [(tmp_path / ".ci-runtime-write-probe",
                      os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)]
    assert not (tmp_path / ".ci-runtime-write-probe").exists()


def test_base_write_probe_refuses_writable_mount_before_open(tmp_path):
    import errno
    import pathlib
    from types import SimpleNamespace

    interpreter = tmp_path / "python"
    interpreter.write_bytes(b"fixture")
    fake_os = SimpleNamespace(statvfs=lambda _: SimpleNamespace(f_flag=0),
                              ST_RDONLY=os.ST_RDONLY)
    with pytest.raises(AssertionError):
        exec(q.BASE_WRITE_PROBE, {"os": fake_os, "pathlib": pathlib,
                                 "errno": errno,
                                 "sys": SimpleNamespace(executable=str(interpreter))})


def test_producer_seals_only_private_writable_modes(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o775)
    module = runtime / "module"
    module.write_bytes(b"fixture")
    module.chmod(0o775)
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    outside.chmod(0o666)
    link = runtime / "link"
    link.symlink_to(outside)
    assert q.seal_runtime(runtime, owner=os.geteuid()) == 2
    assert runtime.stat().st_mode & 0o777 == 0o755
    assert module.stat().st_mode & 0o777 == 0o755
    assert outside.stat().st_mode & 0o777 == 0o666
    assert link.is_symlink()
    with pytest.raises(ValueError, match="symlink escapes"):
        q.runtime_snapshot(runtime, owner=os.geteuid())
    link.unlink()
    assert q.seal_runtime(runtime, owner=os.geteuid()) == 0
    assert q.runtime_snapshot(runtime, owner=os.geteuid())["logical_bytes"] == 7


@pytest.mark.parametrize("kind", ["hardlink", "fifo"])
def test_seal_preflight_prevents_partial_mutation(tmp_path, kind):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o775)
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    outside.chmod(0o666)
    path = runtime / "unsafe"
    if kind == "hardlink":
        os.link(outside, path)
    else:
        os.mkfifo(path)
    with pytest.raises(ValueError, match="runtime seal"):
        q.seal_runtime(runtime, owner=os.geteuid())
    assert runtime.stat().st_mode & 0o777 == 0o775
    assert outside.stat().st_mode & 0o777 == 0o666


def test_runtime_budget(tmp_path, monkeypatch):
    (tmp_path / "module").write_bytes(b"xx")
    (tmp_path / "module").chmod(0o600)
    monkeypatch.setattr(q, "MAX_RUNTIME_BYTES", 1)
    with pytest.raises(ValueError, match="byte budget"):
        q.runtime_snapshot(tmp_path, owner=os.geteuid())


def test_qualification_has_no_persistent_image_or_host_mount():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ci-dependency-runtime-qualification.yml").read_text()
    assert q.BASE in workflow
    assert "--pull never" in workflow
    assert "--read-only" in workflow
    assert "--rm -i" in workflow
    assert "--cidfile" in workflow
    assert "docker container rm -f \"$id\"" in workflow
    assert "trap cleanup EXIT" in workflow
    assert "--tmpfs /tmp:" in workflow
    assert "--memory-swap 3g" in workflow
    assert "docker build" not in workflow
    assert "docker push" not in workflow
    assert "--privileged" not in workflow
    assert "--volume" not in workflow
    assert "type=bind" not in workflow
    assert "docker.sock" not in workflow
    assert "--network none" in workflow
    assert "target=/ci-dependency-store,readonly,volume-nocopy" in workflow
    assert 'docker volume rm "$volume"' in workflow
    assert 'docker volume rm -f' not in workflow
    assert 'docker volume prune' not in workflow
    assert 'test "$(volume_identity)" = "$volume local $owner"' in workflow
    assert 'CI_RUNTIME_VOLUME_RECEIPT' in workflow
    definition = yaml.safe_load(workflow)
    script = definition["jobs"]["qualify-glibc311"]["steps"][1]["run"]
    subprocess.run(["bash", "-n"], input=script, text=True, check=True, timeout=10)


@pytest.mark.parametrize("kind", ["missing", "rw", "nested", "duplicate", "effective-rw", "root-device"])
def test_volume_mount_fails_closed(tmp_path, monkeypatch, kind):
    from types import SimpleNamespace

    store = tmp_path / "store"
    store.mkdir()
    mount = f"31 20 8:1 / {store} ro - ext4 /dev/fixture rw"
    rows = [mount]
    if kind == "missing":
        rows = []
    elif kind == "rw":
        rows = [mount.replace(" ro -", " rw -")]
    elif kind == "nested":
        rows.append(f"32 31 8:1 / {store}/runtime rw - ext4 /dev/fixture rw")
    elif kind == "duplicate":
        rows.append(mount)
    monkeypatch.setattr(q.os, "statvfs", lambda _: SimpleNamespace(
        f_flag=0 if kind == "effective-rw" else os.ST_RDONLY))
    real_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        if path == Path("/"):
            return SimpleNamespace(st_dev=real_stat(store).st_dev +
                                   (0 if kind == "root-device" else 1))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    with pytest.raises(ValueError):
        q.volume_mount_check(store, rows, readonly=True)
    if kind != "effective-rw" and kind != "root-device":
        q.volume_mount_check(store, [mount], readonly=True)


def test_volume_receipt_binds_lock_manifest_and_runtime(tmp_path):
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("manifest")
    snapshot = {"sha256": "a" * 64, "entries": 10, "allocated_bytes": 100}
    interpreter = Path("/opt/python311/bin/python")
    before = q.volume_receipt(tmp_path, snapshot, interpreter)
    assert q.volume_receipt(tmp_path, snapshot, interpreter) == before
    assert q.volume_receipt(tmp_path, dict(snapshot, entries=11), interpreter) != before
    assert q.volume_receipt(tmp_path, snapshot, Path("/other/python")) != before
    (tmp_path / "uv.lock").write_text("different")
    assert q.volume_receipt(tmp_path, snapshot, interpreter) != before
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("different")
    assert q.volume_receipt(tmp_path, snapshot, interpreter) != before


@pytest.mark.parametrize("kind", ["network", "proxy", "receipt", "extra-entry"])
def test_volume_consumer_refuses_before_execution(tmp_path, monkeypatch, kind):
    store = tmp_path / "store"
    store.mkdir()
    (store / "runtime").mkdir()
    source = tmp_path / "source"
    source.mkdir()
    (source / "uv.lock").write_text("lock")
    (source / "pyproject.toml").write_text("manifest")
    monkeypatch.setattr(q, "VOLUME_STORE", store)
    monkeypatch.setattr(q, "volume_mount_check", lambda *a, **kw: None)
    monkeypatch.setattr(q.socket, "if_nameindex",
                        lambda: [(1, "lo"), (2, "eth0")] if kind == "network" else [(1, "lo")])
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    if kind == "proxy":
        monkeypatch.setenv("HTTP_PROXY", "fixture")
    if kind == "extra-entry":
        (store / "unexpected").touch()
    snapshot = {"sha256": "a" * 64, "entries": 10}
    monkeypatch.setattr(q, "runtime_snapshot", lambda *a, **kw: snapshot)
    monkeypatch.setattr(q, "probe_readonly_volume", lambda *a: None)
    monkeypatch.setattr(q, "_consumer", lambda *a, **kw: pytest.fail("unsafe consumer executed"))
    expected = q.volume_receipt(source, snapshot, q.PYTHON)
    if kind == "receipt":
        expected = "0" * 64
    with pytest.raises(ValueError):
        q.volume_phase("consume", tmp_path, source, q.PYTHON, [], ["source-a", expected])


def test_volume_producer_refuses_nonempty_store(tmp_path, monkeypatch):
    (tmp_path / "existing").touch()
    monkeypatch.setattr(q, "VOLUME_STORE", tmp_path)
    monkeypatch.setattr(q, "volume_mount_check", lambda *a, **kw: None)
    monkeypatch.setattr(q, "produce_runtime", lambda *a, **kw: pytest.fail("overwrote volume"))
    with pytest.raises(ValueError, match="empty private volume"):
        q.volume_phase("produce", tmp_path, tmp_path, q.PYTHON, [], [])

@pytest.mark.parametrize("error", [30, 13, 1, 26, 17])
def test_root_volume_write_probe_requires_erofs(tmp_path, monkeypatch, error):
    def denied(path, flags, mode):
        assert path == tmp_path / ".ci-runtime-write-probe"
        assert flags == os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        assert mode == 0o600
        raise OSError(error, "fixture")

    with monkeypatch.context() as patch:
        patch.setattr(q.os, "open", denied)
        if error == 30:
            q.probe_readonly_volume(tmp_path)
        else:
            with pytest.raises(ValueError, match="did not return EROFS"):
                q.probe_readonly_volume(tmp_path)


def test_root_volume_write_probe_rejects_actual_writable_path(tmp_path):
    with pytest.raises(ValueError, match="accepted a write"):
        q.probe_readonly_volume(tmp_path)
    assert (tmp_path / ".ci-runtime-write-probe").is_file()


def _editable_manifest(source):
    (source / "pyproject.toml").write_text(
        '[project]\nname = "agent-ssh-gateway"\nversion = "0.1.61a0"\n'
        '[build-system]\nrequires = ["setuptools>=68.0"]\n'
        'build-backend = "setuptools.build_meta"\n'
    )


def test_editable_contract_matches_existing_backend_pin(tmp_path):
    _editable_manifest(tmp_path)
    assert q.editable_version(tmp_path) == "0.1.61a0"
    from examples.mcp_server import verifier_editable_image as editable
    assert q.BACKEND_HASH in editable.BUILD_PIN.decode()
    assert q.BUILD_CONTRACT == editable.BUILD_CONTRACT


@pytest.mark.parametrize("override", ["uv.toml", "setup.py", "setup.cfg"])
def test_editable_refuses_local_build_override(tmp_path, override):
    _editable_manifest(tmp_path)
    (tmp_path / override).symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="build override"):
        q.editable_version(tmp_path)


@pytest.mark.parametrize("extra", ['dynamic = ["version"]', '[project.scripts]\na = "app:main"'])
def test_editable_refuses_unqualified_metadata(tmp_path, extra):
    _editable_manifest(tmp_path)
    f = tmp_path / "pyproject.toml"
    f.write_text(f.read_text().replace("[build-system]", extra + "\n[build-system]"))
    with pytest.raises(ValueError, match="project contract"):
        q.editable_version(tmp_path)


def test_editable_receipt_binds_backend(tmp_path):
    (tmp_path / "uv.lock").write_text("lock")
    _editable_manifest(tmp_path)
    snapshot = {"sha256": "a" * 64}
    before = q.volume_receipt(tmp_path, snapshot, q.PYTHON, q.BACKEND_HASH)
    assert before != q.volume_receipt(tmp_path, snapshot, q.PYTHON)
    assert before != q.volume_receipt(tmp_path, snapshot, q.PYTHON, "b" * 64)


def test_shared_site_refuses_unprocessed_pth(tmp_path):
    site = tmp_path / "lib/python3.11/site-packages"
    site.mkdir(parents=True)
    assert q.shared_site(tmp_path) == site
    (site / "other.pth").write_text("import sys\n")
    with pytest.raises(ValueError, match="unqualified .pth"):
        q.shared_site(tmp_path)


def test_private_environment_budget_and_symlink_not_followed(tmp_path, monkeypatch):
    private = tmp_path / "private"
    private.mkdir()
    target = tmp_path / "large"
    target.write_bytes(b"x" * 65536)
    (private / "link").symlink_to(target)
    assert q.private_allocated(private) < target.stat().st_blocks * 512
    (private / "file").write_bytes(b"x" * 8192)
    monkeypatch.setattr(q, "PRIVATE_BUDGET", 4096)
    with pytest.raises(ValueError, match="budget"):
        q.private_allocated(private)


def test_editable_native_workflow_uses_pinned_modes():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ci-dependency-runtime-qualification.yml").read_text()
    assert 'git ls-tree "$GITHUB_SHA" -- uv.toml setup.py setup.cfg' in workflow
    assert 'produce-editable | tee' in workflow
    assert 'consume-commands "$consumer" "$receipt" "$portable_receipt"' in workflow
    assert "README.md Makefile app" in workflow
    assert "--network none" in workflow


def test_shared_hooks_require_exact_bytes_and_companion(tmp_path, monkeypatch):
    import hashlib

    payloads = {"_virtualenv.pth": b"import _virtualenv", "_virtualenv.py": b"# fixture",
                "a1_coverage.pth": b"# coverage fixture"}
    pins = {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
    monkeypatch.setattr(q, "SHARED_HOOK_PINS", pins)
    for name, data in payloads.items():
        (tmp_path / name).write_bytes(data)
    assert q.shared_hooks(tmp_path) == pins
    (tmp_path / "a1_coverage.pth").write_bytes(b"# changed")
    with pytest.raises(ValueError, match="shared hook hash mismatch: a1_coverage.pth"):
        q.shared_hooks(tmp_path)
    (tmp_path / "a1_coverage.pth").write_bytes(payloads["a1_coverage.pth"])
    (tmp_path / "_virtualenv.pth").unlink()
    with pytest.raises(ValueError, match="unpaired virtualenv hook"):
        q.shared_hooks(tmp_path)


def test_shared_hook_symlink_refused(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"import _virtualenv")
    (tmp_path / "_virtualenv.pth").symlink_to(target)
    with pytest.raises(ValueError, match="unsafe shared hook"):
        q.shared_hooks(tmp_path)


def test_private_hook_install_copies_only_pinned_small_files(tmp_path, monkeypatch):
    import hashlib
    import json
    import sys
    import sysconfig

    shared = tmp_path / "shared"
    shared.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    payloads = {"a1_coverage.pth": b"# fixture"}
    (shared / "a1_coverage.pth").write_bytes(payloads["a1_coverage.pth"])
    (shared / "dependency.py").write_bytes(b"# should not be copied")
    pins = {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
    monkeypatch.setattr(sys, "argv", ["fixture", str(shared), json.dumps(pins)])
    monkeypatch.setattr(sys, "prefix", str(private))
    monkeypatch.setattr(sysconfig, "get_path", lambda name: str(private))
    exec(q.PRIVATE_HOOK_INSTALL, {})
    assert (private / "a1_coverage.pth").read_bytes() == payloads["a1_coverage.pth"]
    assert (private / "_gateway_shared_runtime.pth").read_text() == str(shared) + "\n"
    assert not (private / "dependency.py").exists()
    with pytest.raises(FileExistsError):
        exec(q.PRIVATE_HOOK_INSTALL, {})


@pytest.mark.parametrize("mode,accepted", [(0o755, True), (0o700, False), (0o777, False)])
def test_editable_launch_cwd_does_not_enter_private_home(tmp_path, mode, accepted):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    scratch.chmod(mode)
    source = scratch / "source"
    source.mkdir()
    home = source / ".qualification-home"
    home.mkdir(mode=0o700)
    if accepted:
        assert q.editable_launch_cwd(source, owner=os.geteuid()) == scratch
        assert home.stat().st_mode & 0o777 == 0o700
    else:
        with pytest.raises(ValueError, match="trusted traversable scratch"):
            q.editable_launch_cwd(source, owner=os.geteuid())


def test_command_env_never_falls_back_to_shared_bin(tmp_path):
    private = tmp_path / "source/.venv"
    uv = Path("/usr/local/bin/uv")
    env = q.command_env({"PATH": "/shared/bin", "HOME": str(tmp_path / "home")}, private, uv)
    assert env["PATH"].split(":") == [str(private / "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    assert env["UV_NO_SYNC"] == env["UV_FROZEN"] == env["UV_OFFLINE"] == "1"
    assert env["UV_PROJECT_ENVIRONMENT"] == env["VIRTUAL_ENV"] == str(private)
    assert env["UV_PYTHON_DOWNLOADS"] == "never"


@pytest.mark.parametrize("kind", ["valid", "writable", "not-elf", "link", "rw-mount"])
def test_shared_ruff_requires_regular_executable_readonly_elf(tmp_path, monkeypatch, kind):
    from types import SimpleNamespace

    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    binary = runtime / "bin/ruff"
    if kind == "link":
        outside = tmp_path / "outside"
        outside.write_bytes(b"\x7fELF")
        outside.chmod(0o755)
        binary.symlink_to(outside)
    else:
        binary.write_bytes(b"not elf" if kind == "not-elf" else b"\x7fELFfixture")
        binary.chmod(0o777 if kind == "writable" else 0o755)
    monkeypatch.setattr(q.os, "statvfs", lambda _: SimpleNamespace(
        f_flag=0 if kind == "rw-mount" else os.ST_RDONLY))
    if kind == "valid":
        assert q.check_shared_ruff(runtime, owner=os.geteuid()) == binary
    else:
        with pytest.raises(ValueError):
            q.check_shared_ruff(runtime, owner=os.geteuid())


@pytest.mark.parametrize("kind", ["valid", "changed", "duplicate", "existing"])
def test_private_cli_install_binds_entrypoints_before_any_write(tmp_path, monkeypatch, kind):
    import importlib.metadata
    import json
    import sys
    from types import SimpleNamespace

    private = tmp_path / "private"
    (private / "bin").mkdir(parents=True)
    runtime = tmp_path / "runtime"
    entries = [SimpleNamespace(name=name, value=target)
               for name, target in q.CI_ENTRYPOINTS.items()]
    if kind == "changed":
        entries[0].value = "wrong:main"
    elif kind == "duplicate":
        entries.append(entries[0])
    elif kind == "existing":
        (private / "bin/pip-audit").touch()
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda **kwargs: entries)
    monkeypatch.setattr(sys, "prefix", str(private))
    monkeypatch.setattr(sys, "executable", str(private / "bin/python"))
    monkeypatch.setattr(sys, "argv", ["fixture", json.dumps(q.CI_ENTRYPOINTS), str(runtime)])
    if kind != "valid":
        with pytest.raises(AssertionError):
            exec(q.PRIVATE_CLI_INSTALL, {})
        assert set(p.name for p in (private / "bin").iterdir()) == (
            {"pip-audit"} if kind == "existing" else set())
        return
    exec(q.PRIVATE_CLI_INSTALL, {})
    for name, target in q.CI_ENTRYPOINTS.items():
        wrapper = private / "bin" / name
        module, function = target.split(":")
        assert wrapper.read_text().startswith(f"#!{private / 'bin/python'} -B\n")
        assert f"from {module} import {function}" in wrapper.read_text()
        assert wrapper.stat().st_mode & 0o777 == 0o755
    assert (private / "bin/ruff").readlink() == runtime / "bin/ruff"


def _catalog_row():
    return {"key": q.PYTHON312_KEY, "version": "3.12.16", "implementation": "cpython",
            "os": "linux", "arch": "x86_64", "libc": "gnu", "variant": "default",
            "path": None, "symlink": None,
            "url": "https://releases.astral.sh/github/python-build-standalone/releases/download/"
                   "20261201/cpython-3.12.16%2B20261201-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"}


def test_python312_catalog_exact_native_entry():
    row = _catalog_row()
    assert q.select_python312_catalog([{"key": "other"}, row]) == row["url"]


@pytest.mark.parametrize("kind", ["missing", "duplicate", "version", "arch", "libc",
                                  "variant", "local", "foreign", "date", "query", "http"])
def test_python312_catalog_rejects_unqualified_entries(kind):
    row = _catalog_row()
    rows = [row]
    if kind == "missing":
        rows = []
    elif kind == "duplicate":
        rows.append(dict(row))
    elif kind in {"version", "arch", "libc", "variant"}:
        row[kind] = "unexpected"
    elif kind == "local":
        row["path"] = "/tmp/python"
    elif kind == "foreign":
        row["url"] = row["url"].replace("releases.astral.sh", "example.invalid")
    elif kind == "date":
        row["url"] = row["url"].replace("%2B20261201", "%2B20261101")
    elif kind == "query":
        row["url"] += "?mirror=1"
    else:
        row["url"] = row["url"].replace("https://", "http://")
    with pytest.raises(ValueError):
        q.select_python312_catalog(rows)


def test_native_catalog_mode_never_applies_to_pull_request():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ci-dependency-runtime-qualification.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.python312_catalog_only" in workflow
    assert 'if [ "$CATALOG_ONLY" = true ]; then' in workflow
    start = workflow.index('if [ "$CATALOG_ONLY" = true ]; then')
    end = workflow.index("volume_intent=1", start)
    discovery = workflow[start:end]
    assert "--network none" in discovery and "--cap-drop ALL" in discovery
    assert "catalog312" in discovery and "exit 0" in discovery
    assert "--mount" not in discovery and "docker volume create" not in discovery


def _python_archive(tmp_path, extra=(), *, baseline=True):
    import hashlib

    path = tmp_path / "python.tar.gz"
    entries = [
        ("python", "dir", "", 0o755),
        ("python/bin/python3.12", "file", b"fixture not executable code", 0o755),
        ("python/bin/python3", "link", "python3.12", 0o777),
        ("python/lib/python3.12/os.py", "file", b"# fixture", 0o644),
        ("python/lib/alias", "link", "../bin/python3", 0o777),
    ] if baseline else []
    with tarfile.open(path, "w:gz") as archive:
        for name, kind, value, mode in [*entries, *extra]:
            member = tarfile.TarInfo(name)
            member.mode = mode
            if kind == "dir":
                member.type = tarfile.DIRTYPE
            elif kind in {"link", "hardlink"}:
                member.type = tarfile.SYMTYPE if kind == "link" else tarfile.LNKTYPE
                member.linkname = value
            elif kind == "fifo":
                member.type = tarfile.FIFOTYPE
            else:
                member.size = len(value)
                archive.addfile(member, io.BytesIO(value))
                continue
            archive.addfile(member)
    path.chmod(0o600)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def test_python_archive_verified_before_extraction(tmp_path):
    archive, digest = _python_archive(tmp_path)
    destination = tmp_path / "unpacked"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        q.unpack_python312_archive(archive, destination, "0" * 64, owner=os.geteuid())
    assert not destination.exists()
    with pytest.raises(ValueError, match="missing reviewed"):
        q.unpack_python312_archive(archive, destination, "", owner=os.geteuid())
    assert not destination.exists()
    receipt = q.unpack_python312_archive(archive, destination, digest, owner=os.geteuid())
    tree = destination / "python"
    assert receipt["archive_sha256"] == digest
    assert receipt["sha256"] == q.runtime_snapshot(tree, owner=os.geteuid())["sha256"]
    assert (tree / "lib/alias").resolve() == tree / "bin/python3.12"
    assert (tree / "bin/python3.12").read_bytes() == b"fixture not executable code"
    assert (tree / "bin/python3.12").stat().st_mode & 0o777 == 0o755
    with pytest.raises(ValueError, match="fresh"):
        q.unpack_python312_archive(archive, destination, digest, owner=os.geteuid())


@pytest.mark.parametrize("extra", [
    ("../escape", "file", b"x", 0o644),
    ("/python/escape", "file", b"x", 0o644),
    ("python/../escape", "file", b"x", 0o644),
    ("other/file", "file", b"x", 0o644),
    ("python/bin/python3.12", "file", b"duplicate", 0o755),
    ("python/bin/python3/child", "file", b"x", 0o644),
    ("python/bin/escape", "link", "../../../escape", 0o777),
    ("python/bin/escape", "link", "/etc/passwd", 0o777),
    ("python/bin/broken", "link", "missing", 0o777),
    ("python/bin/loop", "link", "loop", 0o777),
    ("python/bin/hardlink", "hardlink", "python/bin/python3.12", 0o644),
    ("python/bin/fifo", "fifo", "", 0o644),
    ("python/bin/setuid", "file", b"x", 0o4755),
])
def test_python_archive_unsafe_entries_refused(tmp_path, extra):
    archive, digest = _python_archive(tmp_path, [extra])
    with pytest.raises(ValueError, match="member path|ancestor|symlink|special or hardlinked|member metadata"):
        q.unpack_python312_archive(archive, tmp_path / "unpacked", digest, owner=os.geteuid())
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("limit", ["MAX_PYTHON_ARCHIVE_BYTES", "MAX_PYTHON_TAR_BYTES",
                                   "MAX_PYTHON_TREE_BYTES", "MAX_PYTHON_TREE_ENTRIES"])
def test_python_archive_bounded(tmp_path, monkeypatch, limit):
    archive, digest = _python_archive(tmp_path)
    monkeypatch.setattr(q, limit, 1)
    with pytest.raises((ValueError, tarfile.ReadError)):
        q.unpack_python312_archive(archive, tmp_path / "unpacked", digest, owner=os.geteuid())


def test_python_archive_refuses_linked_input_and_untrusted_parent(tmp_path):
    archive, digest = _python_archive(tmp_path)
    linked = tmp_path / "linked"
    linked.symlink_to(archive)
    with pytest.raises(OSError):
        q.unpack_python312_archive(linked, tmp_path / "unpacked", digest, owner=os.geteuid())
    os.link(archive, tmp_path / "hardlink")
    with pytest.raises(ValueError, match="unsafe Python archive file"):
        q.unpack_python312_archive(archive, tmp_path / "unpacked", digest, owner=os.geteuid())
    (tmp_path / "hardlink").unlink()
    parent = tmp_path / "writable"
    parent.mkdir(mode=0o777)
    parent.chmod(0o777)
    with pytest.raises(ValueError, match="untrusted"):
        q.unpack_python312_archive(archive, parent / "unpacked", digest, owner=os.geteuid())


def test_python_archive_requires_interpreter_and_stdlib(tmp_path):
    archive, digest = _python_archive(tmp_path, [
        ("python/bin/python3.12", "file", b"x", 0o755)
    ], baseline=False)
    with pytest.raises(ValueError, match="standard library"):
        q.unpack_python312_archive(archive, tmp_path / "unpacked", digest, owner=os.geteuid())


@pytest.mark.parametrize("kind", ["hidden-tar", "gzip-trailer", "trailing-budget"])
def test_python_archive_rejects_bad_trailing_stream(tmp_path, monkeypatch, kind):
    import gzip
    import hashlib

    archive, _ = _python_archive(tmp_path)
    compressed = archive.read_bytes()
    plain = gzip.decompress(compressed)
    if kind == "gzip-trailer":
        compressed = compressed[:-1] + bytes([compressed[-1] ^ 0xff])
    elif kind == "hidden-tar":
        compressed = gzip.compress(plain + b"hidden data")
    else:
        compressed = gzip.compress(plain + b"\x00" * 65536)
        monkeypatch.setattr(q, "MAX_PYTHON_TAR_BYTES", len(plain) + 1024)
    archive.write_bytes(compressed)
    digest = hashlib.sha256(compressed).hexdigest()
    with pytest.raises((ValueError, EOFError, OSError, tarfile.ReadError)):
        q.unpack_python312_archive(archive, tmp_path / "unpacked", digest, owner=os.geteuid())


def test_python_archive_counts_implicit_directories_before_writing(tmp_path, monkeypatch):
    archive, digest = _python_archive(tmp_path, [
        ("python/a/b/c/d/file", "file", b"x", 0o644)
    ], baseline=False)
    monkeypatch.setattr(q, "MAX_PYTHON_TREE_ENTRIES", 5)
    destination = tmp_path / "unpacked"
    with pytest.raises(ValueError, match="entry budget"):
        q.unpack_python312_archive(archive, destination, digest, owner=os.geteuid())
    assert not list(destination.iterdir())


@pytest.mark.parametrize("version,minor", [("3.11.18", "311"), ("3.12.16", "312")])
def test_target_abi_requires_exact_version_and_platform(version, minor):
    profile = q.abi_profile(version)
    assert profile["soabi"] == f"cpython-{minor}-x86_64-linux-gnu"
    assert q.validate_target_abi(profile, version) == profile
    for field in profile:
        with pytest.raises(ValueError, match="ABI mismatch"):
            q.validate_target_abi(dict(profile, **{field: "different"}), version)
    with pytest.raises(ValueError, match="unqualified"):
        q.abi_profile("3.12.15")


def _managed_tree_receipt():
    return {"archive_sha256": "a" * 64, "sha256": "b" * 64,
            "entries": 100, "logical_bytes": 1000, "allocated_bytes": 8192}


def test_managed_receipt_is_distinct_from_base_and_binds_tree(tmp_path, monkeypatch):
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("manifest")
    dependencies = {"sha256": "c" * 64}
    # The receipt binds the target, not the Python used to run this test.
    monkeypatch.setattr(q.platform, "python_version", lambda: "different")
    base = q.volume_receipt(tmp_path, dependencies, q.PYTHON)
    managed = _managed_tree_receipt()
    kwargs = {"target_version": q.MANAGED_PYTHON_VERSION,
              "observed_abi": q.abi_profile(q.MANAGED_PYTHON_VERSION),
              "interpreter_snapshot": managed,
              "reviewed_archive_sha256": managed["archive_sha256"]}
    receipt = q.volume_receipt(tmp_path, dependencies, q.PYTHON, **kwargs)
    assert receipt != base
    monkeypatch.setattr(q.platform, "python_version", lambda: "3.11.18")
    assert q.volume_receipt(tmp_path, dependencies, q.PYTHON, **kwargs) == receipt
    kwargs["interpreter_snapshot"] = dict(managed, sha256="d" * 64)
    assert q.volume_receipt(tmp_path, dependencies, q.PYTHON, **kwargs) != receipt
    kwargs["interpreter_snapshot"] = dict(managed, archive_sha256="e" * 64)
    kwargs["reviewed_archive_sha256"] = "e" * 64
    assert q.volume_receipt(tmp_path, dependencies, q.PYTHON, **kwargs) != receipt


@pytest.mark.parametrize("missing", ["observed_abi", "interpreter_snapshot", "reviewed_archive_sha256"])
def test_managed_receipt_requires_complete_evidence(tmp_path, missing):
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("manifest")
    kwargs = {"target_version": q.MANAGED_PYTHON_VERSION,
              "observed_abi": q.abi_profile(q.MANAGED_PYTHON_VERSION),
              "interpreter_snapshot": _managed_tree_receipt(),
              "reviewed_archive_sha256": "a" * 64}
    del kwargs[missing]
    with pytest.raises(ValueError, match="missing"):
        q.volume_receipt(tmp_path, {}, q.PYTHON, **kwargs)
    with pytest.raises(ValueError, match="on base ABI"):
        q.volume_receipt(tmp_path, {}, q.PYTHON, interpreter_snapshot=_managed_tree_receipt())


@pytest.mark.parametrize("field,value", [
    ("archive_sha256", "d" * 64), ("sha256", "bad"), ("sha256", 42),
    ("entries", True), ("entries", 20001), ("logical_bytes", 0),
    ("logical_bytes", 257 * 1024**2), ("allocated_bytes", -1),
    ("allocated_bytes", 601 * 1024**2),
])
def test_managed_interpreter_receipt_rejects_invalid_identity(field, value):
    with pytest.raises(ValueError, match="managed interpreter"):
        q.managed_interpreter_identity(dict(_managed_tree_receipt(), **{field: value}), "a" * 64)


def test_shared_site_is_selected_by_exact_target_version(tmp_path):
    site311 = tmp_path / "lib/python3.11/site-packages"
    site312 = tmp_path / "lib/python3.12/site-packages"
    site311.mkdir(parents=True)
    site312.mkdir(parents=True)
    assert q.shared_site(tmp_path) == site311
    assert q.shared_site(tmp_path, q.MANAGED_PYTHON_VERSION) == site312
    with pytest.raises(ValueError, match="unqualified"):
        q.shared_site(tmp_path, "3.13.0")


def test_catalog_checksum_requires_exact_native_mismatch():
    actual = "a" * 64
    diagnostic = f"SHA256 checksum mismatch\nExpected: {q.PYTHON312_CROSSCHECK}\nActual: {actual}"
    assert q.catalog_checksum_diagnostic(diagnostic, actual) == q.PYTHON312_CROSSCHECK
    for bad in (
        diagnostic.replace("mismatch", "unavailable"),
        diagnostic.replace(q.PYTHON312_CROSSCHECK, "b" * 64),
        diagnostic.replace(actual, "b" * 64),
        diagnostic + f"\nExpected: {q.PYTHON312_CROSSCHECK}",
        diagnostic.replace("Actual:", "Unknown:"),
    ):
        with pytest.raises(ValueError):
            q.catalog_checksum_diagnostic(bad, actual)


def test_native_checksum_mode_is_dispatch_only_and_isolated():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ci-dependency-runtime-qualification.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.python312_checksum_only" in workflow
    section = workflow.split('if [ "$CHECKSUM_ONLY" = true ]; then', 1)[1].split(
        'if [ "$CATALOG_ONLY" = true ]; then', 1)[0]
    assert "--network none" in section
    assert "--read-only" in section and "noexec,size=32m" in section
    assert "checksum312" in section and "--mount" not in section


@pytest.mark.parametrize("kind", ["bookkeeping", "interpreter", "nonempty-temp", "link", "exec"])
def test_negative_install_guard(tmp_path, kind):
    install = tmp_path / "install"
    install.mkdir()
    (install / ".temp").mkdir()
    (install / ".lock").touch()
    if kind == "interpreter":
        (install / q.PYTHON312_KEY).mkdir()
    elif kind == "nonempty-temp":
        (install / ".temp" / "fixture.txt").write_text("data")
    elif kind == "link":
        (install / "link").symlink_to(tmp_path)
    elif kind == "exec":
        (install / ".lock").chmod(0o755)
    if kind == "bookkeeping":
        q.check_negative_install(install)
    else:
        with pytest.raises(ValueError, match="unexpected installed data"):
            q.check_negative_install(install)


@pytest.mark.parametrize("url", [
    "http://releases.astral.sh/archive",
    "https://evil.example/archive",
    "https://github.com.evil.example/archive",
    "https://user@github.com/archive",
    "https://github.com:444/archive",
    "https://github.com/archive#fragment",
])
def test_release_redirect_rejects_unqualified_hosts(url):
    with pytest.raises(ValueError, match="unqualified Python release redirect"):
        q.validate_release_url(url)


def test_release_redirect_accepts_exact_https_release_hosts():
    q.validate_release_url(q.PYTHON312_CATALOG_URL)
    q.validate_release_url("https://release-assets.githubusercontent.com/asset?signature=fixture")


@pytest.mark.parametrize("kind", ["valid", "wrong-hash", "too-large", "truncated", "encoded"])
def test_acquire_python312_checks_stream_before_extraction(tmp_path, monkeypatch, kind):
    import hashlib
    import io

    payload = b"fixture not an interpreter"
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(q, "PYTHON312_ARCHIVE_SHA256", digest if kind != "wrong-hash" else "0" * 64)

    class Response(io.BytesIO):
        status = 200
        headers = {"Content-Length": str(len(payload) + (1 if kind == "truncated" else 0))}
        if kind == "encoded":
            headers["Content-Encoding"] = "gzip"

        def geturl(self):
            return q.PYTHON312_CATALOG_URL

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == q.PYTHON312_CATALOG_URL
            assert timeout == 30
            return Response(payload)

    monkeypatch.setattr(q.urllib.request, "build_opener", lambda *args: Opener())
    if kind == "too-large":
        monkeypatch.setattr(q, "MAX_PYTHON_ARCHIVE_BYTES", 1)
    if kind == "valid":
        assert q.acquire_python312_archive(tmp_path).read_bytes() == payload
    else:
        with pytest.raises(ValueError):
            q.acquire_python312_archive(tmp_path)
    assert not (tmp_path / "managed").exists()


def test_interpreter_receipt_binds_archive_and_tree():
    snapshot = dict(_managed_tree_receipt(), archive_sha256=q.PYTHON312_ARCHIVE_SHA256)
    receipt = q.interpreter_receipt(snapshot)
    assert q.interpreter_receipt(dict(snapshot, sha256="d" * 64)) != receipt
    with pytest.raises(ValueError):
        q.interpreter_receipt(dict(snapshot, archive_sha256="a" * 64))


def test_managed_consumer_refuses_receipt_before_execution(tmp_path, monkeypatch):
    store = tmp_path / "store"
    (store / "managed/python").mkdir(parents=True)
    monkeypatch.setattr(q, "VOLUME_STORE", store)
    monkeypatch.setattr(q, "volume_mount_check", lambda *args, **kwargs: None)
    monkeypatch.setattr(q, "probe_readonly_volume", lambda *args: None)
    monkeypatch.setattr(q.socket, "if_nameindex", lambda: [(1, "lo")])
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    snapshot = dict(_managed_tree_receipt(), archive_sha256=q.PYTHON312_ARCHIVE_SHA256)
    monkeypatch.setattr(q, "managed_tree_snapshot", lambda *args: snapshot)
    monkeypatch.setattr(q, "probe_managed_interpreter",
                        lambda *args, **kwargs: pytest.fail("unverified interpreter executed"))
    with pytest.raises(ValueError, match="producer receipt mismatch"):
        q.managed_interpreter_phase("consume-python312", tmp_path, [], ["source-a", "0" * 64])


def test_native_interpreter_mode_is_dispatch_only_and_readonly():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ci-dependency-runtime-qualification.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.python312_interpreter_only" in workflow
    section = workflow.split('if [ "$INTERPRETER_ONLY" = true ]; then', 1)[1].split(
        'source_archive() {', 1)[0]
    assert section.count("produce-python312") == 1
    assert "--network none" in section and "readonly,volume-nocopy" in section
    assert "consume-python312" in section and "source-a source-b" in section


def test_managed_identity_distinguishes_allocated_blocks_from_content(capsys):
    before = dict(_managed_tree_receipt(), archive_sha256=q.PYTHON312_ARCHIVE_SHA256)
    after = dict(before, allocated_bytes=16384)
    q.verify_managed_unchanged(before, after, "fixture")
    assert q.interpreter_receipt(before) == q.interpreter_receipt(after)
    assert "CI_RUNTIME_PYTHON312_SNAPSHOT_DIFF fixture" in capsys.readouterr().out
    for changed in (dict(after, sha256="d" * 64), dict(after, entries=101),
                    dict(after, logical_bytes=1001)):
        with pytest.raises(ValueError, match="identity changed"):
            q.verify_managed_unchanged(before, changed, "fixture")
    with pytest.raises(ValueError, match="tree budget"):
        q.verify_managed_unchanged(before, dict(after, allocated_bytes=601 * 1024**2), "fixture")


def test_managed_runtime_snapshot_allows_only_exact_interpreter(tmp_path, monkeypatch):
    store = tmp_path / "store"
    monkeypatch.setattr(q, "VOLUME_STORE", store)
    tree = store / "managed/python"
    (tree / "bin").mkdir(parents=True)
    python = tree / "bin/python3.12"
    python.write_bytes(b"fixture")
    python.chmod(0o755)
    runtime = store / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin/python").symlink_to(python)
    q.seal_runtime(runtime, owner=os.geteuid())
    snap = q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=python, managed_tree=tree)
    assert snap["entries"] == 3
    with pytest.raises(ValueError, match="boundary"):
        q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=python, managed_tree=tree.parent)
    (runtime / "bin/python3.11").symlink_to(python)
    with pytest.raises(ValueError, match="escapes"):
        q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=python, managed_tree=tree)
    (runtime / "bin/python3.11").unlink()
    python.chmod(0o777)
    with pytest.raises(ValueError, match="unsafe managed"):
        q.runtime_snapshot(runtime, owner=os.geteuid(), interpreter=python, managed_tree=tree)


def test_managed_dependency_receipt_binds_both_trees(tmp_path):
    (tmp_path / "pyproject.toml").write_text("manifest")
    (tmp_path / "uv.lock").write_text("lock")
    tree = dict(_managed_tree_receipt(), archive_sha256=q.PYTHON312_ARCHIVE_SHA256)
    deps = {"sha256": "c" * 64, "entries": 5, "logical_bytes": 1000, "allocated_bytes": 4096}
    receipt = q.managed_dependency_receipt(tmp_path, deps, tree, q.BACKEND_HASH)
    assert q.managed_dependency_receipt(tmp_path, dict(deps, allocated_bytes=8192),
                                        dict(tree, allocated_bytes=16384), q.BACKEND_HASH) == receipt
    assert q.managed_dependency_receipt(tmp_path, dict(deps, sha256="d" * 64),
                                        tree, q.BACKEND_HASH) != receipt
    assert q.managed_dependency_receipt(tmp_path, deps, dict(tree, sha256="d" * 64),
                                        q.BACKEND_HASH) != receipt
    with pytest.raises(ValueError, match="backend"):
        q.managed_dependency_receipt(tmp_path, deps, tree, "d" * 64)
    with pytest.raises(ValueError, match="budget"):
        q.managed_dependency_receipt(tmp_path, dict(deps, allocated_bytes=601 * 1024**2),
                                     tree, q.BACKEND_HASH)
    (tmp_path / "uv.lock").write_text("changed")
    assert q.managed_dependency_receipt(tmp_path, deps, tree, q.BACKEND_HASH) != receipt


def test_managed_dependency_consumer_checks_receipt_before_execution(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    store.chmod(0o700)
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text("manifest")
    (source / "uv.lock").write_text("lock")
    monkeypatch.setattr(q, "VOLUME_STORE", store)
    monkeypatch.setattr(q, "editable_version", lambda *args: "0.1.0")
    monkeypatch.setattr(q, "volume_mount_check", lambda *args, **kwargs: None)
    monkeypatch.setattr(q, "probe_readonly_volume", lambda *args: None)
    monkeypatch.setattr(q.socket, "if_nameindex", lambda: [(1, "lo")])
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    tree = dict(_managed_tree_receipt(), archive_sha256=q.PYTHON312_ARCHIVE_SHA256)
    deps = {"sha256": "c" * 64, "entries": 5, "logical_bytes": 1000, "allocated_bytes": 4096}
    monkeypatch.setattr(q, "managed_tree_snapshot", lambda *args: tree)
    monkeypatch.setattr(q, "runtime_snapshot", lambda *args, **kwargs: deps)
    monkeypatch.setattr(q, "backend_digest", lambda *args: q.BACKEND_HASH)
    monkeypatch.setattr(q, "probe_managed_interpreter",
                        lambda *args, **kwargs: pytest.fail("unverified interpreter executed"))
    monkeypatch.setattr(q, "_consumer", lambda *args, **kwargs: pytest.fail("unverified consumer"))
    local = q.managed_dependency_receipt(source, deps, tree, q.BACKEND_HASH)

    def build():
        (store / "managed/python").mkdir(parents=True)
        (store / "managed").chmod(0o755)
        (store / "runtime").mkdir()
        (store / "runtime").chmod(0o755)
        (store / "backend").mkdir()
        (store / "backend").chmod(0o755)
        return local, "0" * 64

    q.publish_once(store, q.publication_key(source, target_version=q.MANAGED_PYTHON_VERSION),
                   build, lambda: (local, "0" * 64), target_version=q.MANAGED_PYTHON_VERSION)
    with pytest.raises(ValueError, match="publication receipt mismatch"):
        q.managed_dependency_phase("consume-managed-commands", tmp_path, source, [],
                                   ["source-a", "0" * 64, "0" * 64])
    monkeypatch.setattr(q, "runtime_snapshot", lambda *args, **kwargs: dict(deps, sha256="d" * 64))
    with pytest.raises(ValueError, match="producer receipt mismatch"):
        q.managed_dependency_phase("consume-managed-commands", tmp_path, source, [],
                                   ["source-a", local, "0" * 64])
    monkeypatch.setattr(q, "runtime_snapshot", lambda *args, **kwargs: deps)
    monkeypatch.setattr(q, "observe_portable_artifact", lambda *args, **kwargs: "a" * 64)
    with pytest.raises(ValueError, match="portable managed artifact receipt mismatch"):
        q.managed_dependency_phase("consume-managed-commands", tmp_path, source, [],
                                   ["source-a", local, "0" * 64])


def test_managed_dependencies_workflow_is_dispatch_only():
    workflow = (Path(__file__).resolve().parents[1] /
                ".github/workflows/ci-dependency-runtime-qualification.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.python312_dependencies" in workflow
    section = workflow.split('if [ "$MANAGED_DEPS" = true ]; then', 1)[1].split("exit 0", 1)[0]
    assert section.count("produce-managed-editable") == 1
    assert "CI_RUNTIME_PUBLICATION_SINGLE_FLIGHT_PASS" in section
    assert "consume-managed-commands" in section
    assert '"$receipt" "$portable_receipt"' in section
    assert "--network none" in section and "readonly,volume-nocopy" in section
    assert "source-a source-b" in section


def test_portable_tree_identity_survives_independent_inodes(tmp_path):
    roots = [tmp_path / name for name in ("producer", "consumer")]
    for root in roots:
        root.mkdir()
        root.chmod(0o755)
        (root / "pkg").mkdir()
        (root / "pkg").chmod(0o755)
        (root / "pkg/module.py").write_bytes(b"x=1")
        (root / "pkg/module.py").chmod(0o644)
        (root / "alias").symlink_to("pkg/module.py")
    a, b = roots
    owner = os.geteuid()
    assert q.runtime_snapshot(a, owner=owner)["sha256"] != q.runtime_snapshot(b, owner=owner)["sha256"]
    expected = q.portable_tree_sha256(a, owner=owner)
    assert q.portable_tree_sha256(b, owner=owner) == expected
    (b / "pkg/module.py").write_bytes(b"x=2")
    assert q.portable_tree_sha256(b, owner=owner) != expected
    (b / "pkg/module.py").write_bytes(b"x=1")
    (b / "pkg/module.py").chmod(0o600)
    assert q.portable_tree_sha256(b, owner=owner) != expected
    (b / "pkg/module.py").chmod(0o644)
    (b / "alias").unlink()
    (b / "alias").symlink_to("./pkg/module.py")
    assert q.portable_tree_sha256(b, owner=owner) != expected
    (b / "alias").unlink()
    (b / "alias").symlink_to(a / "pkg/module.py")
    with pytest.raises(ValueError, match="escapes"):
        q.portable_tree_sha256(b, owner=owner)


def test_portable_artifact_receipt_binds_inputs(tmp_path):
    (tmp_path / "pyproject.toml").write_text("manifest")
    (tmp_path / "uv.lock").write_text("lock")
    args = (tmp_path, "a" * 64, q.BACKEND_HASH)
    base = q.portable_artifact_receipt(*args, target_version=q.BASE_PYTHON_VERSION)
    managed = q.portable_artifact_receipt(*args, target_version=q.MANAGED_PYTHON_VERSION,
                                          managed_sha256="b" * 64)
    assert base != managed
    assert managed != q.portable_artifact_receipt(*args, target_version=q.MANAGED_PYTHON_VERSION,
                                                    managed_sha256="c" * 64)
    with pytest.raises(ValueError, match="managed"):
        q.portable_artifact_receipt(*args, target_version=q.MANAGED_PYTHON_VERSION)
    with pytest.raises(ValueError, match="backend"):
        q.portable_artifact_receipt(tmp_path, "a" * 64, "d" * 64,
                                    target_version=q.BASE_PYTHON_VERSION)
    (tmp_path / "uv.lock").write_text("changed")
    assert base != q.portable_artifact_receipt(*args, target_version=q.BASE_PYTHON_VERSION)


def test_publication_key_is_input_identity_not_content(tmp_path):
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("manifest")
    key = q.publication_key(tmp_path)
    assert len(key) == 64
    (tmp_path / "app.py").write_text("source-only change")
    assert q.publication_key(tmp_path) == key
    (tmp_path / "uv.lock").write_text("changed")
    assert q.publication_key(tmp_path) != key


def _publication_fixture(store):
    (store / "runtime").mkdir()
    (store / "runtime").chmod(0o755)
    (store / "backend").mkdir()
    (store / "backend").chmod(0o755)
    (store / "runtime/payload").write_bytes(b"fixture")
    return "a" * 64, "b" * 64


def test_single_flight_concurrent_requests(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    started = Event()
    release = Event()
    barrier = Barrier(2)
    calls = []

    def build():
        calls.append("build")
        started.set()
        assert release.wait(5)
        return _publication_fixture(tmp_path)

    def observe():
        assert (tmp_path / "runtime/payload").read_bytes() == b"fixture"
        return "a" * 64, "b" * 64

    def request():
        barrier.wait(timeout=5)
        return q.publish_once(tmp_path, "c" * 64, build, observe, timeout=5)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(request) for _ in range(2)]
        try:
            assert started.wait(5)
            assert not (tmp_path / "publication.json").exists()
        finally:
            release.set()
        results = [future.result(timeout=5) for future in futures]
    assert calls == ["build"]
    assert sorted(result[0] for result in results) == ["published", "reused"]
    assert all(result[1:] == ("a" * 64, "b" * 64) for result in results)
    assert q.read_publication(tmp_path, "c" * 64) == ("a" * 64, "b" * 64)


def test_failed_publication_never_rebuilds_partial_tree(tmp_path):
    def interrupted():
        (tmp_path / "runtime").mkdir()
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        q.publish_once(tmp_path, "c" * 64, interrupted, lambda: ("a" * 64, "b" * 64))
    assert not (tmp_path / "publication.json").exists()
    with pytest.raises(ValueError, match="incomplete"):
        q.publish_once(tmp_path, "c" * 64, lambda: pytest.fail("rebuilt partial tree"),
                       lambda: pytest.fail("observed incomplete tree"))
    assert (tmp_path / "runtime").is_dir()


def test_publication_reuse_refuses_key_and_content_drift(tmp_path):
    key = "c" * 64
    q.publish_once(tmp_path, key, lambda: _publication_fixture(tmp_path),
                   lambda: pytest.fail("cold observe"))
    original = (tmp_path / "publication.json").read_bytes()
    with pytest.raises(ValueError, match="key"):
        q.publish_once(tmp_path, "d" * 64, lambda: pytest.fail("second build"),
                       lambda: pytest.fail("wrong key"))
    with pytest.raises(ValueError, match="receipt"):
        q.publish_once(tmp_path, key, lambda: pytest.fail("second build"),
                       lambda: ("a" * 64, "d" * 64))
    assert (tmp_path / "publication.json").read_bytes() == original


def test_publication_lock_timeout_does_not_enter_builder(tmp_path):
    import fcntl

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(TimeoutError, match="publication"):
            q.publish_once(tmp_path, "c" * 64, lambda: pytest.fail("unlocked build"),
                           lambda: pytest.fail("unlocked observe"), timeout=0.05)
    finally:
        os.close(fd)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("kind", ["symlink", "oversize", "writable", "hardlink"])
def test_publication_refuses_unsafe_marker(tmp_path, kind):
    _publication_fixture(tmp_path)
    marker = tmp_path / "publication.json"
    if kind == "symlink":
        marker.symlink_to(tmp_path / "runtime/payload")
    else:
        marker.write_bytes(b"x" * (4097 if kind == "oversize" else 10))
        marker.chmod(0o644 if kind == "writable" else 0o444)
        if kind == "hardlink":
            os.link(marker, tmp_path / "backend/alias")
    with pytest.raises((ValueError, OSError)):
        q.read_publication(tmp_path, "c" * 64)


def test_managed_publication_key_and_layout(tmp_path, monkeypatch):
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("manifest")
    base = q.publication_key(tmp_path)
    managed = q.publication_key(tmp_path, target_version=q.MANAGED_PYTHON_VERSION)
    assert managed != base
    monkeypatch.setattr(q, "PYTHON312_ARCHIVE_SHA256", "d" * 64)
    assert q.publication_key(tmp_path, target_version=q.MANAGED_PYTHON_VERSION) != managed
    assert q.publication_key(tmp_path) == base
    store = tmp_path / "store"
    store.mkdir()
    store.chmod(0o700)

    def build():
        (store / "managed/python").mkdir(parents=True)
        (store / "managed").chmod(0o755)
        return _publication_fixture(store)

    result = q.publish_once(store, managed, build, lambda: ("a" * 64, "b" * 64),
                            target_version=q.MANAGED_PYTHON_VERSION)
    assert result == ("published", "a" * 64, "b" * 64)
    assert q.read_publication(store, managed, target_version=q.MANAGED_PYTHON_VERSION) == result[1:]
    with pytest.raises(ValueError, match="entries"):
        q.read_publication(store, managed)
    assert q.publish_once(store, managed, lambda: pytest.fail("second managed build"),
                          lambda: result[1:], target_version=q.MANAGED_PYTHON_VERSION)[0] == "reused"
    with pytest.raises(ValueError, match="receipt"):
        q.publish_once(store, managed, lambda: pytest.fail("second managed build"),
                       lambda: ("c" * 64, "b" * 64), target_version=q.MANAGED_PYTHON_VERSION)
    (store / "managed/unknown").mkdir()
    with pytest.raises(ValueError, match="managed publication entries"):
        q.publish_once(store, managed, lambda: pytest.fail("second managed build"),
                       lambda: pytest.fail("observed unexpected entries"),
                       target_version=q.MANAGED_PYTHON_VERSION)


def test_failed_empty_build_records_intent_before_execution(tmp_path):
    def interrupted():
        assert (tmp_path / ".publication.pending").is_file()
        raise RuntimeError("before first payload")

    with pytest.raises(RuntimeError, match="before first payload"):
        q.publish_once(tmp_path, "c" * 64, interrupted, lambda: ("a" * 64, "b" * 64))
    assert {p.name for p in tmp_path.iterdir()} == {".publication.pending"}
    with pytest.raises(ValueError, match="incomplete"):
        q.publish_once(tmp_path, "c" * 64, lambda: pytest.fail("restarted unknown producer"),
                       lambda: pytest.fail("admitted pending publication"))


def test_process_exit_before_first_payload_refuses_restart(tmp_path):
    import sys

    child = subprocess.run(
        [sys.executable, "-c",
         "import os,sys; from pathlib import Path; "
         "from scripts import qualify_ci_dependency_runtime as q; "
         "q.publish_once(Path(sys.argv[1]), 'c'*64, lambda: os._exit(37), lambda: ('a'*64,'b'*64))",
         str(tmp_path)], timeout=15, capture_output=True)
    assert child.returncode == 37, child.stderr
    assert {p.name for p in tmp_path.iterdir()} == {".publication.pending"}
    with pytest.raises(ValueError, match="incomplete"):
        q.publish_once(tmp_path, "c" * 64, lambda: pytest.fail("restarted unknown producer"),
                       lambda: pytest.fail("admitted pending publication"), timeout=1)


def test_completed_publication_survives_process_exit(tmp_path):
    import sys

    code = """
import sys
from pathlib import Path
from scripts import qualify_ci_dependency_runtime as q
store = Path(sys.argv[1])
def build():
    (store / 'runtime').mkdir()
    (store / 'runtime').chmod(0o755)
    (store / 'backend').mkdir()
    (store / 'backend').chmod(0o755)
    return 'a'*64, 'b'*64
assert q.publish_once(store, 'c'*64, build, lambda: ('a'*64, 'b'*64))[0] == 'published'
"""
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                            timeout=15, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / ".publication.pending").exists()
    assert q.publish_once(tmp_path, "c" * 64, lambda: pytest.fail("rebuilt published payload"),
                          lambda: ("a" * 64, "b" * 64), timeout=1) == ("reused", "a" * 64, "b" * 64)


def test_publication_refuses_symlink_payload_before_marker(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    store.chmod(0o700)
    outside = tmp_path / "outside"
    outside.mkdir()

    def build():
        (store / "runtime").symlink_to(outside, target_is_directory=True)
        (store / "backend").mkdir()
        (store / "backend").chmod(0o755)
        return "a" * 64, "b" * 64

    with pytest.raises(ValueError, match="payload directory"):
        q.publish_once(store, "c" * 64, build, lambda: pytest.fail("unsafe observe"))
    assert not (store / "publication.json").exists()
    assert (store / ".publication.pending").is_file()
    assert not list(outside.iterdir())


def test_publication_consumer_lease_blocks_writer_and_releases(tmp_path):
    key = "c" * 64
    receipts = ("a" * 64, "b" * 64)
    q.publish_once(tmp_path, key, lambda: _publication_fixture(tmp_path), lambda: receipts)
    with q.publication_lease(tmp_path, key) as published:
        assert published == receipts
        q.probe_consumer_lease(tmp_path)
        with q.publication_lease(tmp_path, key, timeout=0.1) as second:
            assert second == receipts
        with pytest.raises(TimeoutError, match="publication"):
            q.publish_once(tmp_path, key, lambda: pytest.fail("unexpected build"),
                           lambda: pytest.fail("writer admitted"), timeout=0.05)
    assert q.reopen_publication(tmp_path, key, receipts, lambda: receipts,
                                timeout=0.1) == receipts


def test_publication_lease_releases_on_exception(tmp_path):
    key = "c" * 64
    receipts = ("a" * 64, "b" * 64)
    q.publish_once(tmp_path, key, lambda: _publication_fixture(tmp_path), lambda: receipts)
    with pytest.raises(RuntimeError, match="consumer failed"):
        with q.publication_lease(tmp_path, key):
            raise RuntimeError("consumer failed")
    assert q.reopen_publication(tmp_path, key, receipts, lambda: receipts,
                                timeout=0.1) == receipts


def test_reopen_publication_is_read_only_on_miss_or_mismatch(tmp_path):
    key = "c" * 64
    receipts = ("a" * 64, "b" * 64)
    with pytest.raises(ValueError, match="incomplete"):
        q.reopen_publication(tmp_path, key, receipts, lambda: pytest.fail("observed miss"))
    assert not list(tmp_path.iterdir())
    q.publish_once(tmp_path, key, lambda: _publication_fixture(tmp_path), lambda: receipts)
    marker = (tmp_path / "publication.json").read_bytes()
    with pytest.raises(ValueError, match="receipt"):
        q.reopen_publication(tmp_path, key, ("d" * 64, "b" * 64),
                             lambda: pytest.fail("observed wrong receipt"))
    with pytest.raises(ValueError, match="receipt"):
        q.reopen_publication(tmp_path, key, receipts, lambda: ("d" * 64, "b" * 64))
    assert (tmp_path / "publication.json").read_bytes() == marker


def test_publication_lease_detects_marker_change(tmp_path):
    key = "c" * 64
    receipts = ("a" * 64, "b" * 64)
    q.publish_once(tmp_path, key, lambda: _publication_fixture(tmp_path), lambda: receipts)
    marker = tmp_path / "publication.json"
    with pytest.raises(ValueError, match="changed"):
        with q.publication_lease(tmp_path, key):
            marker.chmod(0o600)
            marker.write_bytes(marker.read_bytes().replace(b"a" * 64, b"d" * 64))
            marker.chmod(0o444)
    with pytest.raises(ValueError, match="receipt"):
        q.reopen_publication(tmp_path, key, receipts, lambda: pytest.fail("changed receipt"),
                             timeout=0.1)


def test_publication_reuse_refuses_marker_change_during_observe(tmp_path):
    key = "c" * 64
    receipts = ("a" * 64, "b" * 64)
    q.publish_once(tmp_path, key, lambda: _publication_fixture(tmp_path), lambda: receipts)
    marker = tmp_path / "publication.json"

    def observe():
        marker.chmod(0o600)
        marker.write_bytes(marker.read_bytes().replace(b"a" * 64, b"d" * 64))
        marker.chmod(0o444)
        return receipts

    with pytest.raises(ValueError, match="receipt"):
        q.publish_once(tmp_path, key, lambda: pytest.fail("unexpected build"), observe)


@pytest.mark.parametrize("mode", ["reopen-editable", "reopen-managed-editable"])
def test_warm_phase_rejects_empty_store_before_snapshot(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(q, "VOLUME_STORE", tmp_path)
    monkeypatch.setattr(q, "volume_mount_check", lambda *args, **kwargs: None)
    monkeypatch.setattr(q, "editable_version", lambda *args: "0.1.0")
    monkeypatch.setattr(q, "probe_readonly_volume", lambda *args: None)
    monkeypatch.setattr(q.socket, "if_nameindex", lambda: [(1, "lo")])
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(q, "publication_key", lambda *args, **kwargs: "c" * 64)
    monkeypatch.setattr(q, "runtime_snapshot", lambda *args, **kwargs: pytest.fail("observed miss"))
    with pytest.raises(ValueError, match="incomplete"):
        q.reopen_runtime_phase(mode, tmp_path, q.PYTHON, [], ["a" * 64, "b" * 64])
    assert not list(tmp_path.iterdir())


def test_volume_consumer_holds_lease_through_execution(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    store.chmod(0o700)
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text("manifest")
    (source / "uv.lock").write_text("lock")
    monkeypatch.setattr(q, "VOLUME_STORE", store)
    monkeypatch.setattr(q, "volume_mount_check", lambda *args, **kwargs: None)
    monkeypatch.setattr(q, "editable_version", lambda *args: "0.1.0")
    monkeypatch.setattr(q, "probe_readonly_volume", lambda *args: None)
    monkeypatch.setattr(q.socket, "if_nameindex", lambda: [(1, "lo")])
    for key in list(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key)
    snapshot = {"sha256": "a" * 64, "entries": 10}
    monkeypatch.setattr(q, "runtime_snapshot", lambda *args, **kwargs: snapshot)
    monkeypatch.setattr(q, "backend_digest", lambda *args: q.BACKEND_HASH)
    monkeypatch.setattr(q, "observe_portable_artifact", lambda *args, **kwargs: "b" * 64)
    local = q.volume_receipt(source, snapshot, q.PYTHON, q.BACKEND_HASH)
    receipts = (local, "b" * 64)
    key = q.publication_key(source)

    def build():
        _publication_fixture(store)
        return receipts

    q.publish_once(store, key, build, lambda: receipts)
    called = []

    def consumer(*args, **kwargs):
        q.probe_consumer_lease(store)
        with pytest.raises(TimeoutError, match="publication"):
            q.reopen_publication(store, key, receipts, lambda: receipts, timeout=0.05)
        called.append(True)

    monkeypatch.setattr(q, "_consumer", consumer)
    q.volume_phase("consume-commands", tmp_path, source, q.PYTHON, [], ["source-a", *receipts])
    assert called == [True]
    assert q.reopen_publication(store, key, receipts, lambda: receipts, timeout=0.1) == receipts
