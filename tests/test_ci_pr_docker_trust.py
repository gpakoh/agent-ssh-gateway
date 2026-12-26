"""Repository-owned defense against fork PRs selecting host Docker CI labels.

These are workflow topology assertions, NOT a replacement for protected
out-of-repository runner admission (see SECURITY.md / P1-07).
"""

import shlex
from pathlib import Path
from unittest import mock

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
SAME_HEAD = "github.event.pull_request.head.repo.full_name == github.repository"
SAME_BASE = "github.event.pull_request.base.repo.full_name == github.repository"


def _jobs() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def test_origin_gate_precedes_all_pr_checkout_or_shell_steps() -> None:
    jobs = _jobs()
    scope = jobs["scope"]
    assert scope["runs-on"] == "ubuntu-latest"
    assert "github.event_name != 'pull_request'" in scope["if"]
    assert SAME_HEAD in scope["if"]
    assert SAME_BASE in scope["if"]
    assert " || " in scope["if"]
    # First step is the GitHub-mirror checkout (exact-SHA fetch with
    # github.token, no GITEA_TOKEN); the Gitea exact-SHA fetch follows,
    # gated by server_url.
    assert scope["steps"][0]["name"] == "Checkout exact event commit from GitHub"
    assert scope["steps"][1]["name"] == "Checkout exact event commit from Gitea"

    # No privileged PR job may outlive or bypass its originating scope gate.
    for name, job in jobs.items():
        if name == "scope":
            continue
        if name == "e2e":
            assert job["needs"] == ["test"]
            assert jobs["test"]["needs"] == ["scope"]
        elif name in {"fleet-postgres", "build-and-push", "test", "test-gates", "coverage"}:
            assert "scope" in job["needs"]


def test_github_mirror_checkout_uses_exact_sha_fetch_without_gitea_token() -> None:
    """The GitHub mirror has no GITEA_TOKEN secret and no Gitea runner pool.

    Every ``ubuntu-latest`` job that needs the event commit must therefore
    fetch the exact event SHA with ``github.token`` (public repo) when
    ``github.server_url == 'https://github.com'`` and keep the exact-SHA
    Gitea fetch otherwise. Without this, every GitHub run fails in ~10s:
    ``scope`` exits on the unset ``GITEA_TOKEN`` and every dependent job
    is skipped, so the workflow reports failure with zero jobs.
    """
    jobs = _jobs()
    # fleet-postgres is Gitea-only (job-level `github.server_url !=
    # 'https://github.com'` guard) and already checks out via
    # actions/checkout, so it needs no dual path.
    for name in ("scope", "test", "test-gates", "coverage", "e2e"):
        steps = jobs[name]["steps"]
        github_checkout = next(
            (
                s
                for s in steps
                if s.get("name") == "Checkout exact event commit from GitHub"
            ),
            None,
        )
        gitea_checkout = next(
            (
                s
                for s in steps
                if s.get("name") == "Checkout exact event commit from Gitea"
            ),
            None,
        )
        assert github_checkout is not None, name
        assert github_checkout.get("if") == "github.server_url == 'https://github.com'", name
        # No third-party action: act_runner prepares every `uses:` action
        # before evaluating `if`, and Gitea runners cannot reach
        # github.com/actions/checkout. The mirror checkout is the same
        # exact-SHA fetch, authenticated with github.token.
        assert "uses" not in github_checkout, name
        assert github_checkout.get("env") == {"GITHUB_TOKEN": "${{ github.token }}"}, name
        assert 'expected_sha="${{ github.event.pull_request.head.sha || github.sha }}"' in github_checkout.get(
            "run", ""
        ), name
        assert gitea_checkout is not None, name
        assert gitea_checkout.get("if") == "github.server_url != 'https://github.com'", name
        assert gitea_checkout.get("env") == {"GITEA_TOKEN": "${{ secrets.GITEA_TOKEN }}"}, name


def test_coverage_artifacts_use_v4_on_both_servers() -> None:
    """GitHub rejects upload/download-artifact@v3 at "Set up job" and the
    runner prepares every ``uses:`` action before evaluating ``if``, so a
    server_url-gated v3/v4 pair cannot work. Both servers must use v4
    directly (the v4 GHES abort noted in older comments is not reproduced
    on Gitea 28.5.0).
    """
    jobs = _jobs()
    upload = next(s for s in jobs["test"]["steps"] if s.get("name") == "Upload coverage data")
    assert upload["uses"] == "actions/upload-artifact@v4"
    assert upload["with"]["name"] == "coverage-${{ matrix.python-version }}-${{ matrix.shard }}"
    assert upload["with"]["if-no-files-found"] == "error"

    download = next(s for s in jobs["coverage"]["steps"] if s.get("name") == "Download coverage data")
    assert download["uses"] == "actions/download-artifact@v4"
    assert download["with"]["pattern"] == "coverage-${{ matrix.python-version }}-*"
    assert download["with"]["merge-multiple"] is True
    assert download["with"]["path"] == "covdata"


def test_workflows_have_no_empty_expression_placeholders() -> None:
    """GitHub rejects the whole workflow file at parse time on an empty
    ``${{ }}`` expression, even inside a ``run:`` comment: the run is
    recorded as ``completed``/``failure`` with zero jobs and no log
    (observed on every push from 2026-12-24 through 2026-12-25, run
    51656817653 and successors). The expression scanner sees raw text,
    not shell comments, so placeholders must never be written literally.
    """
    workflows = WORKFLOW.parent.glob("*.yml")
    for path in sorted(workflows):
        text = path.read_text(encoding="utf-8")
        assert "${{ }}" not in text, path
        assert "${{\t}}" not in text, path
        assert "${{}}" not in text, path


def test_docker_jobs_require_exact_same_repo_pr_origin() -> None:
    jobs = _jobs()
    for name in ("fleet-postgres", "e2e", "build-and-push"):
        condition = jobs[name]["if"]
        assert SAME_HEAD in condition, name
        assert SAME_BASE in condition, name

    assert jobs["build-and-push"]["runs-on"] == "docker-e2e-ci"
    assert "github.ref_name == 'master'" in jobs["build-and-push"]["if"]
    assert "github.event_name == 'push'" in jobs["build-and-push"]["if"]

    for name in ("deploy", "host-smoke"):
        condition = jobs[name]["if"]
        assert "github.ref_name == 'master'" in condition
        assert "github.event_name == 'push'" in condition
        assert "pull_request" not in condition


def test_trust_boundary_is_explicit_not_claimed_as_isolation() -> None:
    security = (WORKFLOW.parents[2] / "SECURITY.md").read_text(encoding="utf-8")
    assert "shared host Docker daemon" in security
    assert "not a security boundary" in security
    assert "out-of-repository runner admission controls" in security
    assert "registry credential" in security


def _smoke_probe(variable: str, role: str) -> str:
    steps = _jobs()["build-and-push"]["steps"]
    scripts = [step["run"] for step in steps if "run" in step]
    script, = [script for script in scripts if 'GW_ID=""' in script]
    lines = script.splitlines()
    validation = f'[[ "${variable}" =~ ^[0-9a-f]{{64}}$ ]]'
    evidence = f'echo "Smoke fixture {role} ID=${variable}"'
    assert lines.index(validation) < lines.index(evidence)
    prefix = f'if docker exec "${variable}" python3 -c '
    probe, = [line.strip() for line in lines if line.strip().startswith(prefix)]
    argv = shlex.split(probe.removeprefix("if ").removesuffix(" 2>/dev/null; then"))
    assert argv[:5] == ["docker", "exec", f"${variable}", "python3", "-c"]
    assert len(argv) == 6
    return argv[5]


@pytest.mark.parametrize(
    ("variable", "role", "port", "endpoint"),
    [("GW_ID", "gateway", 8085, "/health"), ("MCP_ID", "mcp", 8087, "/healthz")],
)
@pytest.mark.parametrize("status", [200, 201, 204, 301, 302, 307, 308, 404, 503])
def test_smoke_probes_require_exact_http_200(variable, role, port, endpoint, status):
    code = _smoke_probe(variable, role)
    with mock.patch("http.client.HTTPConnection") as factory:
        connection = factory.return_value
        connection.getresponse.return_value.status = status
        with pytest.raises(SystemExit) as result:
            exec(code, {})  # noqa: S102
        assert result.value.code == (status != 200)
        factory.assert_called_once_with("localhost", port, timeout=4)
        connection.request.assert_called_once_with("GET", endpoint)
        connection.getresponse.assert_called_once_with()


@pytest.mark.parametrize("variable,role", [("GW_ID", "gateway"), ("MCP_ID", "mcp")])
@pytest.mark.parametrize("error", [TimeoutError, ConnectionRefusedError])
def test_smoke_probe_transport_failure_is_not_readiness(variable, role, error):
    code = _smoke_probe(variable, role)
    with mock.patch("http.client.HTTPConnection") as factory:
        factory.return_value.request.side_effect = error("unreachable")
        with pytest.raises(error):
            exec(code, {})  # noqa: S102
        factory.return_value.getresponse.assert_not_called()