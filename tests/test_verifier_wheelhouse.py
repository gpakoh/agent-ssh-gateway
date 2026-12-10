"""Contract tests for the internal offline wheelhouse qualification plan."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from examples.mcp_server.verifier_wheelhouse import (
    WheelhouseIdentity,
    build_offline_install_plan,
    validate_pinned_manifest,
)

_PIN = b"demo==1.0 --hash=sha256:" + b"a" * 64 + b"\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _identity() -> WheelhouseIdentity:
    return WheelhouseIdentity(
        trust_domain="gpakoh:fixture",
        effective_inputs_sha256="1" * 64,
        requirements_sha256=_sha(_PIN),
        wheel_index_sha256="2" * 64,
        base_image_sha256="3" * 64,
        python_runtime_sha256="4" * 64,
        installer_sha256="5" * 64,
        selection=("extra:dev", "group:default"),
    )


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("trust_domain", "other:fixture"),
        ("effective_inputs_sha256", "9" * 64),
        ("requirements_sha256", "9" * 64),
        ("wheel_index_sha256", "9" * 64),
        ("base_image_sha256", "9" * 64),
        ("python_runtime_sha256", "9" * 64),
        ("installer_sha256", "9" * 64),
        ("selection", ("extra:test", "group:default")),
    ],
)
def test_wheelhouse_identity_misses_changed_input(field, changed):
    original = _identity()
    assert replace(original, **{field: changed}).key() != original.key()
    assert replace(original, selection=tuple(reversed(original.selection))).key() == original.key()


@pytest.mark.parametrize(
    "change",
    [
        {"trust_domain": " other"},
        {"effective_inputs_sha256": "latest"},
        {"requirements_sha256": "A" * 64},
        {"selection": ("extra:dev", "extra:dev")},
        {"selection": ("extra:dev\nother",)},
        {"selection": ("dev",)},
        {"selection": ("extra:Dev",)},
        {"selection": ("group:dev_test",)},
    ],
)
def test_wheelhouse_identity_rejects_ambiguous_values(change):
    with pytest.raises(ValueError):
        replace(_identity(), **change).key()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"demo==1.0\n",
        _PIN.rstrip(b"\n"),
        _PIN.replace(b"\n", b"\r\n"),
        b"-r other.txt\n",
        b"--index-url https://example.invalid/simple\n" + _PIN,
        b"demo @ https://example.invalid/demo.whl\n",
        b"-e ./project\n",
        _PIN.replace(b"1.0", b"1.*"),
        _PIN.replace(b" --hash", b"; python_version >= '3.11' --hash"),
        _PIN + _PIN.replace(b"demo", b"Demo"),
        _PIN.replace(b"demo", b"demo_pkg") + _PIN.replace(b"demo", b"demo-pkg"),
        _PIN + b"\xff\n",
    ],
)
def test_manifest_rejects_unresolved_or_ambiguous_content(content):
    with pytest.raises(ValueError):
        validate_pinned_manifest(content, _sha(content))


def test_real_locked_export_selects_current_runtime_without_source_changes(tmp_path, capsys):
    import os
    import shutil
    import subprocess
    import tomllib

    from examples.mcp_server.verifier_wheelhouse import flatten_locked_export, select_locked_wheels

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("actual uv executable required")
    project = Path(__file__).resolve().parents[1]
    manifest = (project / "pyproject.toml").read_bytes()
    lock = (project / "uv.lock").read_bytes()
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("UV_", "PIP_"))
        and key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_CACHE_DIR=str(tmp_path))
    result = subprocess.run(
        [uv, "export", "--locked", "--offline", "--no-cache", "--no-config",
         "--no-emit-project", "--no-header", "--no-annotate", "--all-extras",
         "--format", "requirements-txt"],
        cwd=project, env=env, capture_output=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    pins = flatten_locked_export(result.stdout, lock, expected_lock_sha256=_sha(lock))
    validate_pinned_manifest(pins, _sha(pins))
    names = {line.split(b"==", 1)[0].decode() for line in pins.splitlines()}
    assert {"pytest", "ruff", "fastapi", "uvicorn", "mcp", "packaging"} <= names
    assert "agent-ssh-gateway" not in names
    assert (project / "pyproject.toml").read_bytes() == manifest
    assert (project / "uv.lock").read_bytes() == lock
    parsed = tomllib.loads(lock.decode())
    assert len(names) <= len(parsed["package"])
    selection = select_locked_wheels(result.stdout, lock, expected_lock_sha256=_sha(lock))
    assert len(selection.wheels) == len(names)
    assert selection == select_locked_wheels(result.stdout, lock, expected_lock_sha256=_sha(lock))
    assert all(wheel.filename.endswith(".whl") for wheel in selection.wheels)
    assert all(line.count(b"--hash=sha256:") == 1 for line in selection.requirements.splitlines())
    with capsys.disabled():
        print(f"LOCKED_EXPORT packages={len(names)} manifest_bytes={len(pins)} sha256={_sha(pins)}")
        print(f"LOCKED_WHEELS count={len(selection.wheels)} bytes={sum(w.size for w in selection.wheels)} "
              f"manifest_bytes={len(selection.requirements)} sha256={_sha(selection.requirements)}")


def _producer_fixture(payloads):
    import json

    sections = ["version = 1\nrevision = 3"]
    records = []
    for name, wheels in payloads.items():
        entries = []
        hashes = []
        for filename, payload in wheels.items():
            sha = _sha(payload)
            entries.append(
                "{ url = " + json.dumps("https://files.pythonhosted.org/packages/fixture/" + filename)
                + ", hash = " + json.dumps("sha256:" + sha) + f", size = {len(payload)} }}"
            )
            hashes.append(sha)
        sections.append(
            f'[[package]]\nname = "{name}"\nversion = "1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            + 'sdist = { hash = "sha256:' + "f" * 64 + '" }\n'
            + "wheels = [" + ", ".join(entries) + "]"
        )
        records.append(
            f"{name}==1.0 \\\n" + " \\\n".join(f"    --hash=sha256:{sha}" for sha in [*hashes, "f" * 64])
        )
    return ("\n".join(records) + "\n").encode(), ("\n\n".join(sections) + "\n").encode()


@pytest.mark.parametrize("damage", ["lock_digest", "wrong_hash", "sdist_only", "url",
                                   "registry", "no_compatible", "duplicate", "directive",
                                   "extra_marker", "source_path"])
def test_locked_producer_refuses_unapproved_selection(damage):
    from examples.mcp_server.verifier_wheelhouse import select_locked_wheels

    payload = b"fixture-wheel"
    exported, lock = _producer_fixture({"demo": {"demo-1.0-py3-none-any.whl": payload}})
    if damage == "wrong_hash":
        exported = exported.replace(_sha(payload).encode(), b"b" * 64)
    elif damage == "sdist_only":
        exported = b"demo==1.0 --hash=sha256:" + b"f" * 64 + b"\n"
    elif damage == "url":
        lock = lock.replace(b"files.pythonhosted.org", b"unapproved.invalid")
    elif damage == "registry":
        lock = lock.replace(b"https://pypi.org/simple", b"https://unapproved.invalid/simple")
    elif damage == "no_compatible":
        lock = lock.replace(b"py3-none-any.whl", b"cp27-cp27m-win32.whl")
    elif damage == "duplicate":
        exported += exported
    elif damage == "directive":
        exported = b"-r other.txt\n" + exported
    elif damage == "extra_marker":
        exported = exported.replace(b"demo==1.0 ", b'demo==1.0 ; extra == "dev" ')
    elif damage == "source_path":
        lock = lock.replace(b'registry = "https://pypi.org/simple"', b'editable = "."')
    expected = "0" * 64 if damage == "lock_digest" else _sha(lock)
    with pytest.raises(ValueError):
        select_locked_wheels(exported, lock, expected_lock_sha256=expected)


def test_locked_producer_selects_runtime_and_excludes_sdist_hash():
    from examples.mcp_server.verifier_wheelhouse import select_locked_wheels

    payload = b"compatible"
    exported, lock = _producer_fixture({
        "demo": {
            "demo-1.0-py3-none-any.whl": payload,
            "demo-1.0-cp27-cp27m-win32.whl": b"incompatible",
        },
        "other": {"other-1.0-py3-none-any.whl": b"not-selected"},
    })
    exported = exported.replace(b"other==1.0 ", b'other==1.0 ; python_version < "2" ')
    result = select_locked_wheels(exported, lock, expected_lock_sha256=_sha(lock))
    assert len(result.wheels) == 1
    assert result.wheels[0].filename == "demo-1.0-py3-none-any.whl"
    assert result.requirements == f"demo==1.0 --hash=sha256:{_sha(payload)}\n".encode()


@pytest.mark.parametrize("damage", ["short", "long", "digest", "transport", "consumer", "public_scratch"])
def test_locked_producer_cleans_failed_staging(tmp_path, damage):
    import io

    from examples.mcp_server.verifier_wheelhouse import stage_locked_wheelhouse

    root = tmp_path / "scratch"
    root.mkdir(mode=0o700)
    if damage == "public_scratch":
        root.chmod(0o755)
    payload = b"fixture-wheel"
    exported, lock = _producer_fixture({"demo": {"demo-1.0-py3-none-any.whl": payload}})
    visited = []

    def fetch(wheel):
        visited.append(wheel.filename)
        if damage == "transport":
            raise OSError("fixture transport interrupted")
        contents = {
            "short": payload[:-1], "long": payload + b"x", "digest": b"x" * len(payload),
        }.get(damage, payload)
        return io.BytesIO(contents)

    with pytest.raises((ValueError, OSError, RuntimeError)):
        with stage_locked_wheelhouse(
            exported, lock, expected_lock_sha256=_sha(lock), scratch=root, fetch=fetch,
        ) as staged:
            assert damage == "consumer"
            assert (staged.root / "demo-1.0-py3-none-any.whl").read_bytes() == payload
            raise RuntimeError("fixture publication interrupted")
    assert not list(root.iterdir())
    assert len(visited) == (0 if damage == "public_scratch" else 1)


def test_staged_locked_wheelhouse_real_uv_install(tmp_path):
    import io
    import os
    import shutil
    import subprocess
    import sys
    import zipfile

    from examples.mcp_server.verifier_wheelhouse import stage_locked_wheelhouse

    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("actual uv executable required")
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("demo.py", "VALUE = 'PRODUCER_OK'\n")
        archive.writestr("demo-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n")
        archive.writestr("demo-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr("demo-1.0.dist-info/RECORD", "")
    payload = buffer.getvalue()
    exported, lock = _producer_fixture({"demo": {"demo-1.0-py3-none-any.whl": payload}})
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("UV_", "PIP_")) and key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}}
    env.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_CACHE_DIR=str(tmp_path / "cache"))
    with stage_locked_wheelhouse(
        exported, lock, expected_lock_sha256=_sha(lock), scratch=scratch,
        fetch=lambda wheel: io.BytesIO(payload),
    ) as staged:
        root = staged.root
        identity = replace(_identity(), requirements_sha256=_sha(staged.requirements),
                           wheel_index_sha256=staged.wheel_index_sha256)
        destination = tmp_path / "venv"
        plan = build_offline_install_plan(
            uv=Path(uv), python=Path(sys.executable), wheelhouse=root, destination=destination,
            content=staged.requirements, identity=identity, expected_key=identity.key(),
        )
        for argv, data in [(plan.create_argv, None), (plan.install_argv, plan.requirements)]:
            result = subprocess.run(argv, env=env, input=data, capture_output=True, timeout=30, check=False)
            assert result.returncode == 0, result.stderr.decode(errors="replace")
        result = subprocess.run(
            [str(destination / "bin/python3"), "-I", "-c", "import demo; print(demo.VALUE)"],
            env=env, capture_output=True, timeout=10, check=False,
        )
        assert result.returncode == 0 and result.stdout == b"PRODUCER_OK\n"
        assert (root / "demo-1.0-py3-none-any.whl").read_bytes() == payload
    assert not root.exists()
    assert not list(scratch.iterdir())
    assert not (tmp_path / "cache").exists()


def test_observed_index_binds_actual_wheel_bytes_and_names(tmp_path):
    from examples.mcp_server.verifier_wheelhouse import observe_wheel_index

    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture-wheel")
    content = f"demo==1.0 --hash=sha256:{_sha(wheel.read_bytes())}\n".encode()
    observed = observe_wheel_index(tmp_path, content, _sha(content))
    assert observed == observe_wheel_index(tmp_path, content, _sha(content))
    assert len(observed) == 64
    renamed = tmp_path / "demo-1.0-py2-none-any.whl"
    wheel.rename(renamed)
    assert observe_wheel_index(tmp_path, content, _sha(content)) != observed
    renamed.write_bytes(b"changed")
    with pytest.raises(ValueError):
        observe_wheel_index(tmp_path, content, _sha(content))


@pytest.mark.parametrize("damage", ["extra", "missing", "symlink", "hardlink", "fifo",
                                   "wrong_name", "wrong_version", "directory", "root_alias"])
def test_wheel_index_refuses_unqualified_staging(tmp_path, damage):
    import os

    from examples.mcp_server.verifier_wheelhouse import observe_wheel_index

    root = tmp_path / "wheels"
    root.mkdir()
    wheel = root / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture-wheel")
    content = f"demo==1.0 --hash=sha256:{_sha(wheel.read_bytes())}\n".encode()
    if damage == "extra":
        (root / "unexpected.txt").write_text("unknown")
    elif damage == "missing":
        wheel.unlink()
    elif damage in {"symlink", "hardlink"}:
        other = tmp_path / "outside"
        wheel.rename(other)
        if damage == "symlink":
            wheel.symlink_to(other)
        else:
            os.link(other, wheel)
    elif damage == "fifo":
        wheel.unlink()
        os.mkfifo(wheel)
    elif damage == "wrong_name":
        wheel.rename(root / "other-1.0-py3-none-any.whl")
    elif damage == "wrong_version":
        wheel.rename(root / "demo-2.0-py3-none-any.whl")
    elif damage == "directory":
        wheel.unlink()
        wheel.mkdir()
    elif damage == "root_alias":
        root = tmp_path / "alias"
        root.symlink_to(wheel.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        observe_wheel_index(root, content, _sha(content))


def test_wheel_index_rejects_replaced_file_during_read(tmp_path, monkeypatch):
    import os

    from examples.mcp_server import verifier_wheelhouse as module

    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture-wheel")
    content = f"demo==1.0 --hash=sha256:{_sha(wheel.read_bytes())}\n".encode()
    original = os.read
    replaced = False

    def replace_after_read(fd, size):
        nonlocal replaced
        data = original(fd, size)
        if not replaced:
            replaced = True
            wheel.rename(tmp_path / "old")
            wheel.write_bytes(b"fixture-wheel")
        return data

    monkeypatch.setattr(module.os, "read", replace_after_read)
    with pytest.raises(ValueError):
        module.observe_wheel_index(tmp_path, content, _sha(content))
    assert replaced


def test_install_plan_binds_exact_manifest_and_never_uses_persistent_cache(tmp_path):
    from examples.mcp_server.verifier_wheelhouse import observe_wheel_index

    root = tmp_path / "wheels"
    root.mkdir()
    wheel = root / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture-wheel")
    content = f"demo==1.0 --hash=sha256:{_sha(wheel.read_bytes())}\n".encode()
    identity = replace(
        _identity(), requirements_sha256=_sha(content),
        wheel_index_sha256=observe_wheel_index(root, content, _sha(content)),
    )
    args = {
        "uv": Path("/trusted/bin/uv"),
        "python": Path("/trusted/bin/python3"),
        "wheelhouse": root,
        "destination": tmp_path / "venv",
        "content": content,
        "identity": identity,
        "expected_key": identity.key(),
    }
    plan = build_offline_install_plan(**args)
    assert plan.requirements == content
    assert plan.install_argv[-2:] == ("-r", "-")
    for flag in ("--no-cache", "--no-config", "--offline"):
        assert flag in plan.create_argv
        assert flag in plan.install_argv
    assert "--no-index" in plan.install_argv
    assert "--require-hashes" in plan.install_argv
    assert plan.install_argv[plan.install_argv.index("--link-mode") + 1] == "copy"
    with pytest.raises(ValueError, match="identity mismatch"):
        build_offline_install_plan(**{**args, "identity": replace(identity, trust_domain="other")})
    with pytest.raises(ValueError, match="digest mismatch"):
        build_offline_install_plan(**{**args, "content": content.replace(b"1.0", b"1.1")})
    with pytest.raises(ValueError, match="overlap"):
        build_offline_install_plan(**{**args, "destination": root / "venv"})
    with pytest.raises(ValueError, match="path"):
        build_offline_install_plan(**{**args, "wheelhouse": Path("../wheels")})
    wrong = replace(identity, wheel_index_sha256="9" * 64)
    with pytest.raises(ValueError, match="index digest mismatch"):
        build_offline_install_plan(**{**args, "identity": wrong, "expected_key": wrong.key()})
    wheel.rename(root / "demo-1.0-py2-none-any.whl")
    with pytest.raises(ValueError, match="index digest mismatch"):
        build_offline_install_plan(**args)


@pytest.mark.parametrize("budget", ["_MAX_WHEELS", "_MAX_WHEEL_BYTES"])
def test_wheel_index_refuses_exhausted_budget(tmp_path, monkeypatch, budget):
    from examples.mcp_server import verifier_wheelhouse as module

    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fixture-wheel")
    content = f"demo==1.0 --hash=sha256:{_sha(wheel.read_bytes())}\n".encode()
    monkeypatch.setattr(module, budget, 0)
    with pytest.raises(ValueError, match="budget exhausted"):
        module.observe_wheel_index(tmp_path, content, _sha(content))
