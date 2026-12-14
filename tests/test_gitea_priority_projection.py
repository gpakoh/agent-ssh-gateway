"""Priority is authoritative only when observed in one canonical Gitea label."""
from __future__ import annotations

import pytest

from app import coordination_logic as core
from examples.mcp_client_remote.fleet.shared import minimize_issue_payload
from tests.test_py_coordination import FakeClient


def label(name, color="ff0000", identifier=7):
    return {"id": identifier, "name": name, "color": color}


@pytest.mark.parametrize(
    "raw,state,priority,label_id,legacy",
    [
        ([], "unassigned", None, None, True),
        (None, "unknown", None, None, False),
        ([label("P0")], "assigned", "P0", 7, False),
        ([label("P0", "#FF0000")], "assigned", "P0", 7, False),
        ([label("P0", "abcdef")], "invalid_color", None, None, False),
        ([label("P1", "abcdef")], "assigned", "P1", 7, False),
        ([label("P2", "abcdef")], "assigned", "P2", 7, False),
        ([label("P3", "abcdef")], "assigned", "P3", 7, False),
        ([label("p0")], "noncanonical", None, None, False),
        ([label("priority/P1")], "noncanonical", None, None, False),
        ([label(" P0 ")], "noncanonical", None, None, False),
        ([label("P0"), label("P1", identifier=8)], "conflict", None, None, False),
        ([label("P0"), label("p0", identifier=8)], "conflict", None, None, False),
        ([label("P0"), label("P0", identifier=8)], "conflict", None, None, False),
        ([label("P0"), label("P0")], "unknown", None, None, False),
        ([label("storage")], "unassigned", None, None, True),
    ],
)
@pytest.mark.asyncio
async def test_same_priority_on_issue_thread_and_board(raw, state, priority, label_id, legacy):
    client = FakeClient()
    await core.create_thread(
        client, "gpakoh", "agent-ssh-gateway",
        source_project="agent-ssh-gateway", title="P0: example",
        body="Evidence", request_key="priority-read-test-123",
    )
    issue = client.issues[0]
    issue["labels"] = raw
    direct = minimize_issue_payload(issue, provider="gitea")
    thread = await core.open_thread(client, "gpakoh", "agent-ssh-gateway", 1)
    rows, truncated = await core.list_threads_preview(client, "gpakoh", "agent-ssh-gateway")
    assert not truncated
    card = core.board_from_threads([{**rows[0], "coord_state": "open"}])[0]["cards"][0]
    for view in (direct, thread, rows[0], card):
        assert view["priority_state"] == state
        assert view["priority"] == priority
        assert view["priority_label_id"] == label_id
        assert view["priority_color"] == (raw[0]["color"] if priority else None)
        assert view["legacy_title_only_p0"] is legacy
        assert view["title_priority_hint"] == "P0"


@pytest.mark.parametrize("title,expected", [
    ("P0: issue", "P0"), ("[P0] issue", "P0"), (" P1 issue", "P1"),
    ("P2 - issue", "P2"), ("p3: issue", None), ("P00 issue", None),
    ("P0fix", None), ("ordinary P0 issue", None),
])
def test_title_hint_never_authoritative(title, expected):
    view = minimize_issue_payload({"title": title, "labels": []}, provider="gitea")
    assert view["title_priority_hint"] == expected
    assert view["priority"] is None
    assert view["priority_state"] == "unassigned"


def test_github_projection_remains_unchanged():
    view = minimize_issue_payload({"title": "P0", "labels": [label("P0")]}, provider="github")
    assert "priority" not in view
    assert "priority_state" not in view
