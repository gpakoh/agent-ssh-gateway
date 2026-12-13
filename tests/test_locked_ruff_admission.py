"""Exact image tool admission and no-venv primary lint regression."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import mcp_client_tools as tools
import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "docker/sshd/locked-ruff-admission.py"
REQUIREMENTS = ROOT / "docker/sshd/verifier-requirements.txt"


@pytest.fixture
def policy():
    spec = importlib.util.spec_from_file_location("locked_ruff_admission", HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pin():
    raw = REQUIREMENTS.read_bytes()
    version = re.search(rb"ruff==([0-9.]+)", raw).group(1).decode()
    hashes = {value.decode() for value in re.findall(rb"sha256:([0-9a-f]{64})", raw)}
    return version, hashes


@pytest.mark.parametrize("damage", [
    "none", "version", "hash", "registry", "extra_package", "dependency", "uv_config",
    "dynamic", "duplicate", "groups",
])
def test_exact_locked_tool_identity(policy, damage):
    meta = (ROOT / "pyproject.toml").read_bytes()
    lock = (ROOT / "uv.lock").read_bytes()
    version, hashes = _pin()
    if damage == "version":
        version = "1.2.3"
    elif damage == "hash":
        hashes = {"0" * 64}
    elif damage == "registry":
        lock = lock.replace(b'https://pypi.org/simple', b'https://else.invalid/simple')
    elif damage == "extra_package":
        lock += b'\n[[package]]\nname = "local"\nversion = "1.0"\nsource = { editable = "./other" }\n'
    elif damage == "dependency":
        lock = lock.replace(b'name = "ruff"\nversion = ', b'name = "ruff"\ndependencies = [{name = "other"}]\nversion = ')
    elif damage == "uv_config":
        meta += b'\n[tool.uv]\nno-sources = true\n'
    elif damage == "dynamic":
        meta = meta.replace(b'[project]\n', b'[project]\ndynamic = ["version"]\n')
    elif damage == "duplicate":
        lock += b'\n[[package]]\nname = "ruff"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    elif damage == "groups":
        meta += b'\n[dependency-groups]\nextra = []\n'
    assert policy._locked_pin(meta, lock, version, hashes) is (damage == "none")


@pytest.mark.parametrize("damage", ["none", "wrong_hash", "wrong_version", "marker", "duplicate", "missing", "extra"])
def test_export_requires_one_unconditional_exact_pin(policy, damage):
    version, hashes = _pin()
    line = f"ruff=={version}" + "".join(f" --hash=sha256:{h}" for h in sorted(hashes))
    if damage == "wrong_hash":
        line = f"ruff=={version} --hash=sha256:" + "0" * 64
    elif damage == "wrong_version":
        line = line.replace(version, "1.2.3")
    elif damage == "marker":
        line = line.replace(" --hash=", ' ; python_version > "3" --hash=', 1)
    elif damage == "duplicate":
        line += "\n" + line
    elif damage == "missing":
        line = "other==1.0"
    elif damage == "extra":
        line = line.replace("==", "[some]==", 1)
    assert policy._export_matches((line + "\n").encode(), version, hashes) is (damage == "none")


@pytest.fixture
def native_image_fixture(tmp_path, monkeypatch, policy):
    uv = shutil.which("uv")
    ruff = shutil.which("ruff")
    if uv is None or ruff is None:
        pytest.skip("actual uv and Ruff required")
    version, _ = _pin()
    probe = subprocess.run([ruff, "--version"], capture_output=True, check=True, timeout=10)
    if probe.stdout != f"ruff {version}\n".encode():
        pytest.skip("native fixture does not match the image Ruff pin")
    uv, ruff = Path(uv).resolve(), Path(ruff).resolve()
    receipt = tmp_path / "receipt"
    receipt.mkdir()
    (receipt / "requirements.txt").write_bytes(REQUIREMENTS.read_bytes())
    with ruff.open("rb") as stream:
        (receipt / "binary.sha256").write_text(hashlib.file_digest(stream, "sha256").hexdigest() + "\n")
    for key in list(os.environ):
        if key.startswith("UV_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-config"))
    monkeypatch.setattr(policy, "RUFF", ruff)
    monkeypatch.setattr(policy, "UV", uv)
    monkeypatch.setattr(policy, "RECEIPT", receipt)
    # Only fixture authority is substituted. The real image smoke tests
    # the actual root-owned artifact under --read-only/--network none.
    monkeypatch.setattr(policy, "_trusted", lambda path: path.stat())
    return uv, ruff, receipt


def _source(path):
    path.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        (path / name).write_bytes((ROOT / name).read_bytes())
    (path / "sample.py").write_text("answer = 42\n")
    return path


def test_native_exact_export_and_artifact_corruption(tmp_path, monkeypatch, policy, native_image_fixture):
    _, _, receipt = native_image_fixture
    source = _source(tmp_path / "source")
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    assert policy.admit(source)
    assert {p.name: p.read_bytes() for p in source.iterdir()} == before
    assert not (source / ".venv").exists()
    with monkeypatch.context() as patch:
        patch.setenv("UV_INDEX", "https://other.invalid/simple")
        assert not policy.admit(source)
    (source / "uv.toml").touch()
    assert not policy.admit(source)
    (source / "uv.toml").unlink()
    (source / "pyproject.toml").write_bytes(before["pyproject.toml"].replace(b'"ruff",', b'"ruff==0.0.0",'))
    assert not policy.admit(source)
    (source / "pyproject.toml").write_bytes(before["pyproject.toml"])
    (source / "uv.lock").write_bytes(before["uv.lock"].replace(b'ruff', b'other-ruff'))
    assert not policy.admit(source)
    (receipt / "binary.sha256").write_text("0" * 64)
    with pytest.raises(policy.ArtifactError):
        policy.admit(source)


def test_native_candidate_dev_extra_is_distinct_from_all_extras(tmp_path, policy, native_image_fixture):
    source = _source(tmp_path / "source")
    assert policy.admit(source, dev_only=True)
    metadata = source / "pyproject.toml"
    lock = source / "uv.lock"
    raw = metadata.read_text()
    assert raw.count('  "ruff",\n') == 1
    raw = raw.replace('  "ruff",\n', '', 1)
    raw = raw.replace('\n[build-system]\n', '\nlint = ["ruff"]\n\n[build-system]\n', 1)
    metadata.write_text(raw)
    raw_lock = lock.read_text()
    root_start = raw_lock.index('name = "agent-ssh-gateway"')
    root_end = raw_lock.index('[[package]]', root_start)
    root = raw_lock[root_start:root_end]
    assert root.count('    { name = "ruff" },\n') == 1
    root = root.replace('    { name = "ruff" },\n', '', 1)
    root = root.replace('\n[package.metadata]\n', '\nlint = [{ name = "ruff" }]\n\n[package.metadata]\n', 1)
    root = root.replace('{ name = "ruff", marker = "extra == \'dev\'" }',
                        '{ name = "ruff", marker = "extra == \'lint\'" }')
    root = root.replace('provides-extras = ["dev"]', 'provides-extras = ["dev", "lint"]')
    lock.write_text(raw_lock[:root_start] + root + raw_lock[root_end:])
    # The graph is still valid for all extras, but the original candidate
    # verifier would not install Ruff when syncing just --extra dev.
    assert policy.admit(source)
    assert not policy.admit(source, dev_only=True)
    assert not (source / ".venv").exists()


def test_native_candidate_two_cold_lints_with_no_environment(tmp_path, monkeypatch, native_image_fixture):
    from examples.mcp_server import candidate_verifier as verifier

    uv, ruff, receipt = native_image_fixture
    launcher = tmp_path / "admission.py"
    launcher.write_text(
        "import runpy\nfrom pathlib import Path\n"
        f"m = runpy.run_path({str(HELPER)!r})\n"
        "g = m['admit'].__globals__\n"
        f"g.update(RUFF=Path({str(ruff)!r}), UV=Path({str(uv)!r}), "
        f"RECEIPT=Path({str(receipt)!r}), _trusted=lambda path: path.stat())\n"
        "raise SystemExit(m['main']())\n"
    )
    monkeypatch.setattr(verifier, "_LOCKED_RUFF_HELPER", str(launcher))
    monkeypatch.setattr(verifier, "_LOCKED_RUFF_COMMAND",
                        f"{shlex.quote(sys.executable)} -I -S -B {shlex.quote(str(launcher))}")
    monkeypatch.setattr(verifier, "_LOCKED_RUFF_BIN_DIR", str(ruff.parent))
    monkeypatch.setattr(verifier, "_WHEELHOUSE_HELPER", str(tmp_path / "no-wheelhouse"))
    # Any unexpected normal sync must fail, not create an environment.
    # The admission helper invokes the actual pinned uv by absolute path.
    denied_bin = tmp_path / "denied-bin"
    denied_bin.mkdir()
    denied_uv = denied_bin / "uv"
    denied_uv.write_text("#!/bin/sh\nexit 99\n")
    denied_uv.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = str(denied_bin) + os.pathsep + env["PATH"]
    elapsed = []
    for index in range(2):
        source = _source(tmp_path / f"source-{index}")
        if index:
            (source / "sample.py").write_text("print(undefined_name)\n")
        (source / ".gitignore").write_text(".ruff_cache/\n.venv/\n")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.name=Verifier",
                        "-c", "user.email=verifier@example.invalid",
                        "commit", "-qm", "source"], check=True)
        sha = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        script = verifier.build_candidate_verifier_script(
            staging_root=source, expected_sha=sha, required_checks=["ruff check sample.py"],
            run_id="a" * 32, verifier_image="sha256:" + "a" * 64,
        ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(source))}", 1)
        before = time.monotonic()
        result = subprocess.run(["sh"], input=script, env=env, text=True, capture_output=True, timeout=60)
        elapsed.append(round((time.monotonic() - before) * 1000))
        assert result.returncode == (83 if index else 0), (result.stdout, result.stderr)
        assert result.stdout.count("MCP_VERIFY_DEPENDENCY_BOOTSTRAP=locked_ruff") == 1
        import base64
        import json

        frame = next(line.split(":", 1)[1] for line in result.stdout.splitlines()
                     if line.startswith("MCP_CHECK_RECEIPT_V1:"))
        proof = json.loads(base64.urlsafe_b64decode(frame + "=" * (-len(frame) % 4)))
        assert proof["exit_code"] == index
        assert proof["command"] == "ruff check sample.py"
        assert proof["primary_tool"]["path"] == str(ruff)
        assert "F821" in proof["stdout_tail"] if index else "All checks passed" in proof["stdout_tail"]
        assert not (source / ".venv").exists()
        assert not subprocess.check_output(["git", "-C", str(source), "status", "--porcelain"])
    print(f"CANDIDATE_LOCKED_RUFF cold_checks_ms={elapsed} syncs=0 checks=2")


def test_native_primary_two_cold_lints_and_no_replay(tmp_path, monkeypatch, native_image_fixture, capsys):
    uv, ruff, receipt = native_image_fixture
    base = tmp_path / "verifier"
    base.mkdir(mode=0o700)
    monkeypatch.setenv("MCP_VERIFIER_ROOT", str(base))
    monkeypatch.setattr(tools, "_verifier_root_bootstrap", lambda _: [])
    # Execute the real production script under the real per-project flock
    # and watchdog with fixture-only substitutions for immutable image paths.
    launcher = tmp_path / "admission.py"
    launcher.write_text(
        "import runpy\nfrom pathlib import Path\n"
        f"m = runpy.run_path({str(HELPER)!r})\n"
        "g = m['admit'].__globals__\n"
        f"g.update(RUFF=Path({str(ruff)!r}), UV=Path({str(uv)!r}), "
        f"RECEIPT=Path({str(receipt)!r}), _trusted=lambda path: path.stat())\n"
        "raise SystemExit(m['main']())\n"
    )
    env = dict(os.environ)
    env["PATH"] = str(uv.parent) + os.pathsep + env["PATH"]
    elapsed = []
    sizes = []
    for index in range(2):
        source = _source(tmp_path / f"source-{index}")
        root = Path(tools._verifier_project_root(str(source)))
        if index:
            (source / "sample.py").write_text("print(undefined_name)\n")
        script = tools._build_primary_script("ruff", str(source), ["sample.py"])
        script = script.replace("/usr/local/libexec/mcp-verifier/locked-ruff-admission.py", shlex.quote(str(launcher)))
        script = script.replace("/usr/bin/python3 -I -S -B", shlex.quote(sys.executable) + " -I -S -B")
        script = script.replace('= /usr/bin/uv ];', f'= {shlex.quote(str(uv))} ];')
        script = script.replace("/usr/bin/ruff check", shlex.quote(str(ruff)) + " check")
        before = {p.name: p.read_bytes() for p in source.iterdir()}
        start = time.monotonic()
        result = subprocess.run(["sh", "-c", script], env=env, capture_output=True, timeout=60, text=True)
        elapsed.append(round((time.monotonic() - start) * 1000))
        assert result.returncode == index, (result.stdout, result.stderr)
        assert "VERIFIER_LOCKED_IMAGE_TOOL: ruff" in result.stderr
        assert "VERIFIER_CHECK_PHASE: sync" not in result.stderr
        assert result.stderr.count("VERIFIER_CHECK_PHASE: execute") == 1
        assert "F821" in result.stdout if index else "All checks passed" in result.stdout
        assert not (root / ".venv").exists() and not (root / ".sync-incomplete-v1").exists()
        assert (root / ".sync.lock").is_file()
        assert {p.name: p.read_bytes() for p in source.iterdir()} == before
        sizes.append(sum(p.lstat().st_blocks * 512 for p in [root, *root.rglob("*")]))
    with capsys.disabled():
        print(f"LOCKED_RUFF cold_checks_ms={elapsed} verifier_allocated_bytes={sizes} venvs=0")



@pytest.mark.parametrize(("damage", "reason"), [
    ("ancestor_type", "image_ancestor_type"),
    ("ancestor_owner", "image_ancestor_owner"),
    ("ancestor_mode", "image_ancestor_mode"),
    ("file_type", "image_file_type"),
    ("file_owner", "image_file_owner"),
    ("file_mode", "image_file_mode"),
    ("file_links", "image_file_links"),
    ("none", None),
])
def test_image_trust_predicates_are_distinct_and_fail_closed(policy, monkeypatch, damage, reason):
    import stat
    from types import SimpleNamespace

    trusted = Path("/fixed/image/ruff")

    def observation(path):
        value = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_nlink=1)
        if path == trusted:
            value.st_mode = stat.S_IFREG | 0o755
            if damage == "file_type":
                value.st_mode = stat.S_IFLNK | 0o777
            elif damage == "file_owner":
                value.st_uid = 1000
            elif damage == "file_mode":
                value.st_mode |= 0o020
            elif damage == "file_links":
                value.st_nlink = 2
        elif path == trusted.parent:
            if damage == "ancestor_type":
                value.st_mode = stat.S_IFLNK | 0o777
            elif damage == "ancestor_owner":
                value.st_uid = 1000
            elif damage == "ancestor_mode":
                value.st_mode |= 0o002
        return value

    monkeypatch.setattr(Path, "lstat", observation)
    if reason is None:
        policy._trusted(trusted)
    else:
        with pytest.raises(policy.ArtifactError, match=f"^{reason}$"):
            policy._trusted(trusted)


def test_image_only_preflight_and_safe_diagnostic(policy, monkeypatch, native_image_fixture, capsys):
    _, _, receipt = native_image_fixture
    monkeypatch.setattr(sys, "argv", ["locked-ruff-admission.py", "--verify-image"])
    assert policy.main() == 0
    assert capsys.readouterr().out == "LOCKED_RUFF_IMAGE_RECEIPT: verified\n"

    def denied(path):
        if path == receipt / "binary.sha256":
            raise policy.ArtifactError("image_file_mode")

    monkeypatch.setattr(policy, "_trusted", denied)
    assert policy.main() == 90
    output = capsys.readouterr()
    assert "digest:image_file_mode" in output.err
    assert str(receipt) not in output.err
    assert output.out == ""


def test_native_root_owned_binary_paths(policy):
    # This additional check does not substitute ownership or link metadata.
    # It runs on the actual Alpine executor, not generic developer systems.
    if not Path("/etc/alpine-release").is_file() or not all(
        path.is_file() for path in (policy.RUFF, policy.UV)
    ):
        pytest.skip("native Alpine executor binaries required")
    policy._trusted(policy.RUFF)
    policy._trusted(policy.UV)


def test_only_ruff_primary_has_image_admission_before_sync():
    script = tools._build_primary_script("ruff", "/safe/project", ["src"])
    assert script.index("flock -n 9") < script.index("locked-ruff-admission.py")
    assert script.index("locked-ruff-admission.py") < script.index("VERIFIER_CHECK_PHASE: sync")
    assert 'if [ "$_MCP_RUFF_ADMISSION_RC" -ne 3 ]' in script
    assert "VERIFIER_LOCKED_IMAGE_TOOL: ruff" in script
    for tool in ("pytest", "mypy", "compileall"):
        assert "locked-ruff-admission.py" not in tools._build_primary_script(tool, "/safe/project", ["src"])
