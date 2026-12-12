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
    assert "--mount" not in workflow
    definition = yaml.safe_load(workflow)
    script = definition["jobs"]["qualify-glibc311"]["steps"][1]["run"]
    subprocess.run(["bash", "-n"], input=script, text=True, check=True, timeout=10)
