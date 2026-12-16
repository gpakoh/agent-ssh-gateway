"""Qualify the existing Debian MCP release as a mixed static-unit verifier.

Run only inside the exact built image, unprivileged, offline, with a read-only
root and private tmpfs. The checked units are inert and never installed/started.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

_TIMER = """# Offline qualification fixture only. Do not install or enable automatically.
[Unit]
Description=Inert CI BuildKit arming witness fixture

[Timer]
OnActiveSec=60s
AccuracySec=100ms
RandomizedDelaySec=0
RemainAfterElapse=yes
Persistent=no
WakeSystem=no
OnClockChange=no
OnTimezoneChange=no
FixedRandomDelay=no
DeferReactivation=no
Unit=ci-buildkit-arming-witness.service
"""
_SERVICE = """# Offline qualification fixture only. No marker or recovery action.
[Unit]
Description=Inert CI BuildKit arming witness target

[Service]
Type=oneshot
ExecStart=/usr/bin/true
TimeoutStartSec=15s
TimeoutStopSec=3s
TimeoutStartFailureMode=kill
TimeoutStopFailureMode=kill
KillMode=control-group
Restart=no
UMask=0077
NoNewPrivileges=yes
PrivateNetwork=yes
PrivateDevices=yes
PrivateTmp=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectControlGroups=yes
InaccessiblePaths=/var/run/docker.sock /var/lib/ci-cpu-pools /run/ci-admission /media/1TB/Python
MemoryMax=32M
CPUQuota=50%
TasksMax=8
"""
_UNIT = "ci-buildkit-arming-witness"
_CHECK = (
    "systemd-analyze --generators=no --man=no --recursive-errors=no verify "
    f"tests/fixtures/{_UNIT}.timer tests/fixtures/{_UNIT}.service"
)
_PATH = "/usr/local/bin:/usr/bin:/bin"


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, timeout=10,
    ).strip()


def qualify(image: str) -> None:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("qualification requires exact built image ID")
    if os.getuid() != 1000 or os.getgid() != 1000:
        raise ValueError("qualification requires the runtime verifier user")
    # Python -I excludes candidate cwd/PYTHONPATH. Import only fixed image code.
    sys.path[:0] = ["/app", "/app/examples/mcp_server"]
    from examples.mcp_server import candidate_verifier as verifier

    env = {"PATH": _PATH, "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
    os.environ.update(env)
    version = subprocess.check_output(
        ["/usr/bin/systemd-analyze", "--version"], env=env, text=True, timeout=10,
    ).splitlines()[0]
    if not version.startswith("systemd 257 (257.13-1~deb13u1)"):
        raise ValueError("systemd package does not match the qualified target")
    sha = hashlib.sha256(Path("/usr/bin/systemd-analyze").read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="systemd-verifier-qualification-") as tmp:
        root = Path(tmp) / "repo"
        fixtures = root / "tests" / "fixtures"
        fixtures.mkdir(parents=True)
        (fixtures / f"{_UNIT}.timer").write_text(_TIMER, encoding="utf-8")
        (fixtures / f"{_UNIT}.service").write_text(_SERVICE, encoding="utf-8")
        (root / "test_inert.py").write_text(
            "import unittest\n\n\nclass Inert(unittest.TestCase):\n"
            "    def test_inert(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (root / ".gitignore").write_text("__pycache__/\n.ruff_cache/\n", encoding="utf-8")
        _git(root, "init", "-q")
        _git(root, "config", "user.name", "Verifier Qualification")
        _git(root, "config", "user.email", "verifier@example.invalid")
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "inert fixtures")
        head = _git(root, "rev-parse", "HEAD")
        checks = ["ruff check test_inert.py", "ruff format --check test_inert.py",
                  "python3 -m unittest -q test_inert", _CHECK, "git diff --check HEAD"]

        def run(required: list[str], revision: str) -> tuple[subprocess.CompletedProcess[str], str]:
            run_id = os.urandom(16).hex()
            script = verifier.build_candidate_verifier_script(
                staging_root=root, expected_sha=revision, required_checks=required,
                run_id=run_id, verifier_image=image,
            ).replace("SOURCE=/candidate-src", f"SOURCE={shlex.quote(str(root))}", 1)
            result = subprocess.run(
                ["/bin/sh"], input=script, env=env, text=True, capture_output=True,
                timeout=60, check=False,
            )
            return result, run_id

        result, run_id = run(checks, head)
        if result.returncode != 0:
            failure = verifier._structured_verifier_failure(
                result.returncode, checks, result.stdout, result.stderr,
                run_id=run_id, verifier_image=image,
            )
            raise RuntimeError(f"static verifier qualification failed: {failure.code} {failure.details}")
        receipts = verifier._parse_check_receipts(
            result.stdout, run_id=run_id, verifier_image=image, required_checks=checks,
        )
        tool = receipts[3]["primary_tool"]
        if (len(receipts) != len(checks) or tool.get("name") != "systemd-analyze"
                or tool.get("sha256") != sha or tool.get("version") != version
                or any(r["mutation_changed"] for r in receipts)):
            raise ValueError("mixed check evidence does not match the image toolchain")
        # A real invalid unit must fail in the same isolated image, not pass
        # on version/tool availability alone.
        (fixtures / f"{_UNIT}.service").write_text(
            "[Service]\nType=oneshot\nExecStart=/nonexistent-verifier-fixture\n",
            encoding="utf-8",
        )
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "invalid fixture")
        invalid_head = _git(root, "rev-parse", "HEAD")
        negative, negative_run = run([_CHECK], invalid_head)
        failure = verifier._structured_verifier_failure(
            negative.returncode, [_CHECK], negative.stdout, negative.stderr,
            run_id=negative_run, verifier_image=image,
        )
        if (negative.returncode != 83 or failure.code != "CANDIDATE_CHECK_FAILED"
                or failure.details.get("check_index") != 0):
            raise ValueError("invalid static unit was not rejected by the actual parser")
        if _git(root, "status", "--porcelain"):
            raise ValueError("qualification source mutated")
    print(f"SYSTEMD_VERIFIER_QUALIFICATION_PASS image={image} tool_sha256={sha} version={version}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: qualify_systemd_verifier.py <exact-image-id>")
    qualify(sys.argv[1])
