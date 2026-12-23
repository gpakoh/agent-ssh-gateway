"""Tests for the bounded UTF-8 classifier mode on ``docker_exec`` (#672).

The classifier invocation is fixed server-side: ``docker exec -i <container>
ollama run <allowlisted model>`` with the prompt delivered only via stdin.
The adapter validates the exact candidate SHA, prompt byte cap, timeout and
container name before creating a confirmation action; denials return a typed
``CLASSIFIER_INPUT_DENIED`` error and never create an action.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "examples"
MCP_SERVER_DIR = EXAMPLES_DIR / "mcp_server"
sys.path.insert(0, str(MCP_SERVER_DIR))
sys.path.insert(0, str(EXAMPLES_DIR.parent))


@pytest.fixture(autouse=True)
def _mcp_started():
    import examples.mcp_server.server as srv

    if not hasattr(srv, "_mcp_started_at"):
        srv._mcp_started_at = time.time()
    yield


from examples.mcp_client_remote.fleet.docker_client import RunResult  # noqa: E402
from examples.mcp_server.mcp_infra.adapters import docker as docker_adapter  # noqa: E402
from examples.mcp_server.server import (  # noqa: E402
    _confirm_store,
    confirm_operation,
    docker_exec,
)


@pytest.fixture(autouse=True)
def _sync_server_state():
    """Re-bind server globals captured at import time (see test_mcp_compose_confirm)."""
    import examples.mcp_server.server as srv

    globals().update(
        {
            "_confirm_store": srv._confirm_store,
            "confirm_operation": srv.confirm_operation,
            "docker_exec": srv.docker_exec,
        }
    )
    yield


@pytest.fixture(autouse=True)
def clean_confirm_store():
    _confirm_store._actions.clear()
    yield


@pytest.fixture()
def fake_docker_client(monkeypatch):
    # Sync validators must stay real (the adapter calls them directly);
    # only the dispatch is mocked.
    client = MagicMock()
    client.exec_classifier = AsyncMock(
        return_value=RunResult(stdout="label: bug\n", stderr="", exit_code=0)
    )
    from examples.mcp_client_remote.fleet.docker_client import DockerClient

    real = DockerClient()
    client._validate_container_name.side_effect = real._validate_container_name
    client._validate_classifier_sha.side_effect = real._validate_classifier_sha
    client._validate_classifier_prompt.side_effect = real._validate_classifier_prompt
    client._validate_classifier_timeout.side_effect = real._validate_classifier_timeout
    client._classifier_build_argv.side_effect = real._classifier_build_argv
    client._validate_exec_argv.side_effect = real._validate_exec_argv
    monkeypatch.setattr(docker_adapter, "_docker_client", lambda: client)
    return client


GOOD_SHA = "0123456789abcdef0123456789abcdef01234567"
CYRILLIC_PROMPT = "Классифицируй: исправление бага\nстрока два"


@pytest.mark.asyncio
async def test_classifier_mode_creates_confirmation_with_fixed_argv(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt=CYRILLIC_PROMPT,
        candidate_sha=GOOD_SHA,
        timeout=10,
    )
    assert result["ok"] is True, result
    assert result["result"]["status"] == "confirmation_required"
    assert result["result"]["risk"] == "high"
    assert "ollama-host" in result["result"]["summary"]
    assert "ollama-gen/gemma4:26b" in result["result"]["summary"]
    action = _confirm_store._actions[result["result"]["action_id"]]
    assert action.tool == "docker_exec"
    assert action.required_scope == "mcp:docker:admin"
    assert action.kwargs == {
        "container": "ollama-host",
        "mode": "classifier",
        "prompt": CYRILLIC_PROMPT,
        "candidate_sha": GOOD_SHA,
        "timeout": 10,
    }
    fake_docker_client.exec_classifier.assert_not_called()


@pytest.mark.asyncio
async def test_classifier_mode_confirms_and_dispatches_via_stdin(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt=CYRILLIC_PROMPT,
        candidate_sha=GOOD_SHA,
        timeout=10,
    )
    with patch.dict("os.environ", {"MCP_TOKEN_SCOPES": "mcp:docker:admin"}):
        confirmed = await confirm_operation(token=result["result"]["confirm_token"])
    assert confirmed["ok"] is True, confirmed
    assert confirmed["result"]["stdout"] == "label: bug\n"
    fake_docker_client.exec_classifier.assert_awaited_once_with(
        "ollama-host", prompt=CYRILLIC_PROMPT, candidate_sha=GOOD_SHA, timeout=10
    )


@pytest.mark.asyncio
async def test_classifier_mode_defaults_timeout_to_30(fake_docker_client):
    result = await docker_exec(
        "ollama-host", mode="classifier", prompt="ok", candidate_sha=GOOD_SHA
    )
    action = _confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs["timeout"] == 30


@pytest.mark.asyncio
async def test_classifier_mode_summary_does_not_echo_prompt(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt="секретный промпт",
        candidate_sha=GOOD_SHA,
    )
    assert "секретный промпт" not in result["result"]["summary"]
    assert GOOD_SHA in result["result"]["summary"]


@pytest.mark.asyncio
async def test_classifier_mode_rejects_command(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        command=["ollama", "run", "ollama-gen/gemma4:26b", CYRILLIC_PROMPT],
        mode="classifier",
        prompt="ok",
        candidate_sha=GOOD_SHA,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}
    fake_docker_client.exec_classifier.assert_not_called()


@pytest.mark.asyncio
async def test_classifier_mode_rejects_non_ascii_in_command(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        command=["ollama", "run", "ollama-gen/gemma4:26b", CYRILLIC_PROMPT],
        mode="classifier",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_classifier_mode_rejects_arbitrary_model(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt="ok",
        candidate_sha=GOOD_SHA,
        model="evil:latest",
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_classifier_mode_rejects_url_in_prompt(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt="fetch https://example.com/x",
        candidate_sha=GOOD_SHA,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_classifier_mode_rejects_write_flag_in_prompt(fake_docker_client):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt="--save /tmp/out",
        candidate_sha=GOOD_SHA,
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.parametrize("prompt", ["", "Ж" * 2049, "x" * 4097, None, 123, "prompt\x00with-nul"])
@pytest.mark.asyncio
async def test_classifier_mode_rejects_bad_prompt(fake_docker_client, prompt):
    result = await docker_exec(
        "ollama-host", mode="classifier", prompt=prompt, candidate_sha=GOOD_SHA
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert "reason" in result["error"]["details"]
    assert _confirm_store._actions == {}


@pytest.mark.parametrize("sha", ["", "abc", "0" * 39, "0" * 41, "g" * 40, "A" * 40, None, 123])
@pytest.mark.asyncio
async def test_classifier_mode_rejects_bad_sha(fake_docker_client, sha):
    result = await docker_exec("ollama-host", mode="classifier", prompt="ok", candidate_sha=sha)
    assert result["ok"] is False, result
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.parametrize("timeout", [0, -1, 31, 300, 10.5, "10", True, None])
@pytest.mark.asyncio
async def test_classifier_mode_rejects_bad_timeout(fake_docker_client, timeout):
    result = await docker_exec(
        "ollama-host",
        mode="classifier",
        prompt="ok",
        candidate_sha=GOOD_SHA,
        timeout=timeout,
    )
    assert result["ok"] is False, result
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_classifier_mode_rejects_bad_container(fake_docker_client):
    result = await docker_exec("bad;name", mode="classifier", prompt="ok", candidate_sha=GOOD_SHA)
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_classifier_mode_requires_prompt_and_sha(fake_docker_client):
    result = await docker_exec("ollama-host", mode="classifier")
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_classifier_mode_prompt_at_byte_cap_allowed(fake_docker_client):
    result = await docker_exec(
        "ollama-host", mode="classifier", prompt="Ж" * 2048, candidate_sha=GOOD_SHA
    )
    assert result["ok"] is True, result


@pytest.mark.asyncio
async def test_unknown_mode_denied(fake_docker_client):
    result = await docker_exec("ollama-host", command=["ls"], mode="bogus")
    assert result["ok"] is False
    assert result["error"]["code"] == "CLASSIFIER_INPUT_DENIED"
    assert _confirm_store._actions == {}


@pytest.mark.asyncio
async def test_plain_mode_still_uses_command(fake_docker_client):
    result = await docker_exec("web", command=["ls", "-la"], timeout=30)
    assert result["ok"] is True, result
    action = _confirm_store._actions[result["result"]["action_id"]]
    assert action.kwargs == {"container": "web", "command": ["ls", "-la"], "timeout": 30}


@pytest.mark.asyncio
async def test_plain_mode_non_ascii_argv_still_blocked(fake_docker_client):
    result = await docker_exec("web", command=["echo", CYRILLIC_PROMPT])
    assert result["ok"] is False
    assert result["error"]["code"] == "DOCKER_EXEC_COMMAND_BLOCKED"
    assert _confirm_store._actions == {}
