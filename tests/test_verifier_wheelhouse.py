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


def test_install_plan_binds_exact_manifest_and_never_uses_persistent_cache():
    args = {
        "uv": Path("/trusted/bin/uv"),
        "python": Path("/trusted/bin/python3"),
        "wheelhouse": Path("/trusted/wheels"),
        "destination": Path("/private/venv"),
        "content": _PIN,
        "identity": _identity(),
        "expected_key": _identity().key(),
    }
    plan = build_offline_install_plan(**args)
    assert plan.requirements == _PIN
    assert plan.install_argv[-2:] == ("-r", "-")
    for flag in ("--no-cache", "--no-config", "--offline"):
        assert flag in plan.create_argv
        assert flag in plan.install_argv
    assert "--no-index" in plan.install_argv
    assert "--require-hashes" in plan.install_argv
    assert plan.install_argv[plan.install_argv.index("--link-mode") + 1] == "copy"
    with pytest.raises(ValueError, match="identity mismatch"):
        build_offline_install_plan(**{**args, "identity": replace(_identity(), trust_domain="other")})
    with pytest.raises(ValueError, match="digest mismatch"):
        build_offline_install_plan(**{**args, "content": _PIN.replace(b"1.0", b"1.1")})
    with pytest.raises(ValueError, match="overlap"):
        build_offline_install_plan(**{**args, "destination": Path("/trusted/wheels/venv")})
    with pytest.raises(ValueError, match="path"):
        build_offline_install_plan(**{**args, "wheelhouse": Path("../wheels")})
