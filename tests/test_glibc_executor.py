"""glibc verifier-executor: Dockerfile, compose service and manifest routing.

The Alpine executor cannot install manylinux wheels (torch), so projects
whose requirements pull torch/sentence-transformers need a glibc plane.
These tests pin the image contract and the routing decision without
building the image.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_glibc_dockerfile_is_debian_and_verifier_only():
    dockerfile = (ROOT / "docker/sshd-glibc/Dockerfile").read_text(encoding="utf-8")
    assert dockerfile.startswith("FROM debian:bookworm-slim")
    # Verifier-only: no agent runtime, node or JDK.
    assert "opencode" not in dockerfile.lower()
    assert "nodejs" not in dockerfile.lower()
    assert "openjdk" not in dockerfile.lower()
    # Same trust boundary as the Alpine executor.
    assert "COPY --chmod=0444 locked-ruff-admission.py" in dockerfile
    assert "locked-ruff-admission.py --verify-image" in dockerfile
    assert "sshd-entrypoint" in dockerfile
    assert "PasswordAuthentication no" in dockerfile
    assert "PubkeyAuthentication yes" in dockerfile


def test_glibc_requirements_use_manylinux_ruff_hash():
    requirements = (ROOT / "docker/sshd-glibc/verifier-requirements.txt").read_text(
        encoding="utf-8"
    )
    # manylinux_2_17_x86_64 wheel hash for ruff 0.16.1 (not the musllinux one).
    assert "39897739f112253ee4fdd2e8aa9a4f9ded99fb2be367d5f31dfa4ded6025584c" in requirements
    assert "67e1e1e3fa4f0c82f0e36d4cd61e661f6e7a6196cb1aa92fe0828fa7b8f257cd" not in requirements


def test_compose_declares_glibc_sshd_service():
    compose = (ROOT / "docker/docker-compose.yml").read_text(encoding="utf-8")
    assert "  glibc-sshd:" in compose
    assert "container_name: ssh-gateway-glibc-sshd" in compose
    assert "SSH_GATEWAY_GLIBC_SSHD_IMAGE:-web-ssh-gateway-sshd-glibc:latest" in compose
    assert "dockerfile: Dockerfile" in compose
    assert "glibc_sshd_host_keys" in compose


def test_torch_manifest_detection():
    from mcp_client_tools import _needs_glibc_executor

    assert _needs_glibc_executor(["docker/requirements.txt"], {"docker/requirements.txt": "sentence-transformers>=2.2.0\n"})
    assert _needs_glibc_executor(["requirements.txt"], {"requirements.txt": "torch>=2.0\n"})
    assert not _needs_glibc_executor(["requirements.txt"], {"requirements.txt": "# torch comment\nfastapi==0.115.0\n"})
    assert not _needs_glibc_executor(["requirements.txt"], {})
    assert not _needs_glibc_executor(["requirements.txt"], {"requirements.txt": "requests==2.32.3\n"})
