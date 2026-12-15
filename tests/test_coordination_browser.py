"""Browser Coordination board: admin authorization and read-only Gitea access."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.auth_middleware import AuthIdentity
from app.routers import coordination as route
from examples.mcp_server import coordination as core


def identity(token_type: str, role: str | None = None) -> AuthIdentity:
    return AuthIdentity(
        token_type=token_type, token="masked", name="caller",
        scopes=("*",), role=role,
    )


def test_browser_assets_never_embed_secrets_or_untrusted_html() -> None:
    from pathlib import Path

    script = Path("app/static/coordination.js").read_text(encoding="utf-8")
    html = Path("app/static/coordination.html").read_text(encoding="utf-8")
    assert "innerHTML" not in script
    assert "textContent" in script
    assert "credentials:\"same-origin\"" in script
    assert "GITEA_TOKEN" not in script
    assert "<script src=\"/static/coordination.js\" defer></script>" in html
    assert "<script>" not in html


def test_browser_route_requires_admin_role(monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth_middleware import require_any_auth

    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[require_any_auth] = lambda: identity("web-ui", "viewer")
    with TestClient(app) as client:
        denied = client.get("/coordination")
        assert denied.status_code == 403
        denied_api = client.get("/api/coordination/board?project=agent-ssh-gateway")
        assert denied_api.status_code == 403

    app.dependency_overrides[require_any_auth] = lambda: identity("web-ui", "admin")
    with TestClient(app) as client:
        allowed = client.get("/coordination")
        assert allowed.status_code == 200
        assert "Py Coordination" in allowed.text
        assert allowed.headers["Cache-Control"] == "no-store"


def test_board_refuses_auth_disabled_mode(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(route, "settings", SimpleNamespace(api_auth_enabled=False))
    with pytest.raises(HTTPException) as error:
        route._admin_only(identity("master"))
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_read_only_gitea_principal_must_match_event_writer(monkeypatch) -> None:
    monkeypatch.setenv("COORDINATION_GITEA_WRITER_LOGIN", "gpakoh")
    async with route._ReadOnlyGitea("dummy", "https://git.xloud.ru/api/v1") as client:
        monkeypatch.setattr(client, "_get", AsyncMock(return_value={"login": "foreign-user"}))
        with pytest.raises(ValueError, match="differs"):
            await client.get_user()
        client._get.assert_awaited_once_with("user")


@pytest.mark.asyncio
async def test_browser_issue_list_filters_pull_requests_before_pagination(monkeypatch) -> None:
    # Without type=issues, a PR-heavy repository can hide real Issues beyond
    # the bounded Gitea issue scan even when local filtering discards PR rows.
    async with route._ReadOnlyGitea("dummy", "https://git.xloud.ru/api/v1") as client:
        fetch = AsyncMock(return_value=[])
        monkeypatch.setattr(client, "_get", fetch)
        assert await client.list_issues("gpakoh", "agent-ssh-gateway", state="all", limit=50, page=3) == []
        fetch.assert_awaited_once_with(
            "repos/gpakoh/agent-ssh-gateway/issues",
            state="all", type="issues", limit=50, page=3,
        )


def test_browser_access_is_admin_only() -> None:
    assert route._admin_only(identity("master")).token_type == "master"
    assert route._admin_only(identity("web-ui", "admin")).role == "admin"
    for who in (
        identity("web-ui", "viewer"), identity("web-ui", "operator"),
        identity("agent"), identity("agent", "admin"),
    ):
        with pytest.raises(HTTPException) as exc:
            route._admin_only(who)
        assert exc.value.status_code == 403


def test_project_requires_registration_and_rejects_candidate(monkeypatch) -> None:
    class Registry:
        def project_info(self, project):
            if project == "not-registered":
                from app.workspace.registry import WorkspacePolicyError
                raise WorkspacePolicyError("no such project")
            return {"type": "candidate-clone" if project == "candidate-test" else "source"}

    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    assert route._source_project("agent-ssh-gateway") == "agent-ssh-gateway"
    for value, status in (("../escape", 400), ("not-registered", 404), ("candidate-test", 404)):
        with pytest.raises(HTTPException) as e:
            route._source_project(value)
        assert e.value.status_code == status


def test_read_only_credential_fail_closed(monkeypatch) -> None:
    monkeypatch.delenv("COORDINATION_GITEA_READ_TOKEN", raising=False)
    with pytest.raises(HTTPException) as e:
        route._source_config()
    assert e.value.status_code == 503
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "dummy")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "http://127.0.0.1/api/v1")
    with pytest.raises(HTTPException) as e:
        route._source_config()
    assert e.value.status_code == 503
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")
    assert route._source_config() == ("dummy", "gpakoh", "https://git.xloud.ru/api/v1")


class FakeGitea:
    instances: list[FakeGitea] = []

    def __init__(self, token, base):
        assert token == "fake-read-token"
        assert base == "https://git.xloud.ru/api/v1"
        self.requests = 0
        self.instances.append(self)
        self.issues = [
            {
                "number": 634, "title": "Cleanup blocker",
                "html_url": "https://git.xloud.ru/gpakoh/agent-ssh-gateway/issues/634",
                "body": core._header(kind="issue", key="browser-issue-634",
                                     source="business-analytics-service", state="open") + "\nEvidence",
                "state": "open", "updated_at": "2026-10-23T08:00:00Z",
                "labels": [{"id": 7, "name": "P0", "color": "ff0000"}],
            },
            {
                "number": 635, "title": "An ordinary pull request",
                "body": "not a coordination issue",
                "pull_request": {"url": "https://git.xloud.ru/api/v1/pulls/635"},
            },
        ]
        self.comments = [{
            "id": 1, "body": core._header(kind="event", key="browser-event-635",
                                         state="accepted") + "\nWorking",
            "user": {"login": "gpakoh"}, "created_at": "2026-10-23T08:15:00Z",
        }]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def list_issues(self, owner, repo, *, state, limit, page):
        self.requests += 1
        assert owner == "gpakoh" and repo == "agent-ssh-gateway"
        return self.issues[(page - 1) * limit:page * limit]

    async def get_issue(self, owner, repo, number):
        self.requests += 1
        return next(x for x in self.issues if x["number"] == number)

    async def list_issue_timeline(self, owner, repo, number, *, limit, page):
        self.requests += 1
        return [
            {"type": "comment", **row}
            for row in self.comments[(page - 1) * limit:page * limit]
        ]

    async def get_user(self):
        self.requests += 1
        return {"login": "gpakoh"}


@pytest.mark.asyncio
async def test_browser_board_and_thread_are_gitea_backed(monkeypatch) -> None:
    class Registry:
        def project_info(self, project):
            return {"type": "source"}

    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")
    monkeypatch.setattr(route, "_ReadOnlyGitea", FakeGitea)
    response = await route.browser_coordination_board(
        project="agent-ssh-gateway", limit=20, offset=0, _identity=identity("web-ui", "admin")
    )
    data = __import__("json").loads(response.body)
    assert response.headers["Cache-Control"] == "no-store"
    assert data["read_only"] is True
    assert data["source_origin"] == "https://git.xloud.ru"
    assert data["count"] == 1 and data["truncated"] is False
    assert data["count_exact"] is True
    assert data["source_scan_truncated"] is False
    assert all(c["count_exact"] is True for c in data["columns"])
    assert [c["count"] for c in data["columns"]] == [0, 1, 0, 0]
    card = data["columns"][1]["cards"][0]
    assert card["number"] == 634
    assert card["priority"] == "P0"
    assert card["priority_label_id"] == 7
    assert card["priority_color"] == "ff0000"
    assert card["priority_state"] == "assigned"
    thread_response = await route.browser_coordination_thread(
        project="agent-ssh-gateway", issue_number=634, _identity=identity("web-ui", "admin")
    )
    thread_data = __import__("json").loads(thread_response.body)
    assert thread_data["thread"]["coord_state"] == "accepted"
    assert thread_data["thread"]["priority"] == "P0"
    assert thread_data["thread"]["priority_label_id"] == 7
    assert thread_data["thread"]["history"][0]["body"] == "Working"


@pytest.mark.asyncio
async def test_browser_board_keeps_zero_comment_issue_when_gitea_timeline_is_null(monkeypatch):
    import json

    class Registry:
        def project_info(self, project):
            return {"type": "source"}

    class NullTimelineGitea(FakeGitea):
        def __init__(self, token, base):
            super().__init__(token, base)
            self.issues[0]["comments"] = 0
            self.comments = []

        async def list_issue_timeline(self, owner, repo, number, *, limit, page):
            self.requests += 1
            return None

    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")
    monkeypatch.setattr(route, "_ReadOnlyGitea", NullTimelineGitea)

    response = await route.browser_coordination_board(
        project="agent-ssh-gateway", limit=20, offset=0, _identity=identity("web-ui", "admin")
    )
    data = json.loads(response.body)
    assert data["count"] == 1
    assert data["count_exact"] is True
    assert data["incomplete_thread_numbers"] == []
    assert [column["count"] for column in data["columns"]] == [1, 0, 0, 0]
    assert data["columns"][0]["cards"][0]["number"] == 634

    thread = await route.browser_coordination_thread(
        project="agent-ssh-gateway", issue_number=634, _identity=identity("web-ui", "admin")
    )
    detail = json.loads(thread.body)["thread"]
    assert detail["coord_state"] == "open"
    assert detail["history_truncated"] is False


@pytest.mark.asyncio
async def test_browser_long_thread_keeps_partial_state_explicit(monkeypatch) -> None:
    import json

    class Registry:
        def project_info(self, project):
            return {"type": "source"}

    class RepeatedPageGitea(FakeGitea):
        async def list_issue_timeline(self, owner, repo, number, *, limit, page):
            self.requests += 1
            return [
                {
                    "id": idx + 1,
                    "type": "comment",
                    "body": "untrusted",
                    "user": {"login": "other"},
                }
                for idx in range(50)
            ]

    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")
    monkeypatch.setattr(route, "_ReadOnlyGitea", RepeatedPageGitea)

    board = await route.browser_coordination_board(
        project="agent-ssh-gateway", limit=20, offset=0, _identity=identity("web-ui", "admin")
    )
    board_data = json.loads(board.body)
    assert board_data["truncated"] is True
    assert board_data["count_exact"] is False
    assert all(c["count_exact"] is False for c in board_data["columns"])
    assert board_data["count"] == 0
    assert board_data["incomplete_thread_numbers"] == [634]

    thread = await route.browser_coordination_thread(
        project="agent-ssh-gateway", issue_number=634, _identity=identity("web-ui", "admin")
    )
    thread_data = json.loads(thread.body)["thread"]
    assert thread_data["history_truncated"] is True
    assert thread_data["coord_state"] is None
    assert len(thread_data["history"]) == 50
    assert "close_state_sha256" not in thread_data


@pytest.mark.asyncio
async def test_board_missing_credential_does_not_call_gitea(monkeypatch) -> None:
    class Registry:
        def project_info(self, project):
            return {"type": "source"}
    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.delenv("COORDINATION_GITEA_READ_TOKEN", raising=False)
    fake = AsyncMock()
    monkeypatch.setattr(route, "_ReadOnlyGitea", fake)
    with pytest.raises(HTTPException) as error:
        await route.browser_coordination_board(
            project="agent-ssh-gateway", limit=20, offset=0, _identity=identity("master")
        )
    assert error.value.status_code == 503
    fake.assert_not_called()


@pytest.mark.asyncio
async def test_gitea_error_is_sanitized(monkeypatch) -> None:
    class Registry:
        def project_info(self, project):
            return {"type": "source"}
    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")

    class Denied(FakeGitea):
        async def list_issues(self, owner, repo, *, state, limit, page):
            request = httpx.Request("GET", "https://git.xloud.ru/api/v1/repos/gpakoh/agent-ssh-gateway/issues")
            response = httpx.Response(403, request=request)
            raise httpx.HTTPStatusError("token leak", request=request, response=response)

    monkeypatch.setattr(route, "_ReadOnlyGitea", Denied)
    with pytest.raises(HTTPException) as error:
        await route.browser_coordination_board(
            project="agent-ssh-gateway", limit=20, offset=0, _identity=identity("master")
        )
    assert error.value.status_code == 503
    assert "token leak" not in str(error.value.detail)


@pytest.mark.asyncio
async def test_browser_has_no_mutation_transport(monkeypatch) -> None:
    async with route._ReadOnlyGitea("dummy", "https://git.xloud.ru/api/v1") as client:
        assert not hasattr(client, "post")
        assert not hasattr(client, "create_coord_issue")
        assert not hasattr(client, "create_coord_comment")


@pytest.mark.asyncio
async def test_browser_board_paginates_and_preserves_gitea_issue_state(monkeypatch) -> None:
    import json

    class Registry:
        def project_info(self, project):
            return {"type": "source"}

    class ManyIssues(FakeGitea):
        def __init__(self, token, base):
            super().__init__(token, base)
            self.issues = [
                {
                    "number": n,
                    "title": f"Coordination #{n}",
                    "html_url": f"https://git.xloud.ru/gpakoh/agent-ssh-gateway/issues/{n}",
                    "body": core._header(
                        kind="issue", key=f"pagination-issue-{n}",
                        source="agent-ssh-gateway", state="open",
                    ) + "\nVerified",
                    "state": "closed" if n == 28 else "open",
                    "comments": 0,
                    "updated_at": "2026-11-17T00:00:00Z",
                }
                for n in range(1, 56)
            ]
            self.comments = []

    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")
    monkeypatch.setattr(route, "_ReadOnlyGitea", ManyIssues)

    async def page(at):
        response = await route.browser_coordination_board(
            project="agent-ssh-gateway", limit=25, offset=at,
            _identity=identity("web-ui", "admin"),
        )
        assert response.headers["Cache-Control"] == "no-store"
        return json.loads(response.body)

    first, middle, last = await page(0), await page(25), await page(50)
    assert [first["offset"], middle["offset"], last["offset"]] == [0, 25, 50]
    assert [first["page_scan_count"], middle["page_scan_count"], last["page_scan_count"]] == [25, 25, 5]
    assert [first["next_offset"], middle["next_offset"], last["next_offset"]] == [25, 50, None]
    assert [first["previous_offset"], middle["previous_offset"], last["previous_offset"]] == [None, 0, 25]
    assert [first["count"], middle["count"], last["count"]] == [25, 25, 5]
    assert all(not item["count_exact"] and item["truncated"] for item in (first, middle, last))

    def numbers(page):
        return [card["number"] for column in page["columns"] for card in column["cards"]]

    assert numbers(first) == list(range(1, 26))
    assert numbers(middle) == list(range(26, 51))
    assert numbers(last) == list(range(51, 56))
    card28 = next(card for col in middle["columns"] for card in col["cards"] if card["number"] == 28)
    assert card28["gitea_issue_state"] == "closed"
    assert middle["columns"][0]["state"] == "open"


@pytest.mark.asyncio
async def test_browser_pagination_skips_incomplete_without_repeating_or_losing_next_page(
    monkeypatch,
) -> None:
    import json

    class Registry:
        def project_info(self, project):
            return {"type": "source"}

    class IncompleteFirstIssue(FakeGitea):
        def __init__(self, token, base):
            super().__init__(token, base)
            self.issues = [
                {
                    "number": n,
                    "title": f"Thread {n}",
                    "html_url": f"https://git.xloud.ru/gpakoh/agent-ssh-gateway/issues/{n}",
                    "body": core._header(
                        kind="issue", key=f"incomplete-{n}",
                        source="agent-ssh-gateway", state="open",
                    ) + "\nVerified",
                    "state": "open", "comments": 0,
                    "updated_at": "2026-11-17T00:00:00Z",
                }
                for n in range(1, 4)
            ]
            self.comments = []

    async def incomplete(client, owner, repo, number):
        if number == 2:
            return None, True
        return "open", False

    monkeypatch.setattr(route, "get_registry", lambda: Registry())
    monkeypatch.setenv("COORDINATION_GITEA_READ_TOKEN", "fake-read-token")
    monkeypatch.setenv("COORDINATION_GITEA_API_BASE", "https://git.xloud.ru/api/v1")
    monkeypatch.setattr(route, "_ReadOnlyGitea", IncompleteFirstIssue)
    monkeypatch.setattr(route, "preview_thread_state", incomplete)

    response1 = await route.browser_coordination_board(
        project="agent-ssh-gateway", limit=2, offset=0, _identity=identity("master")
    )
    first = json.loads(response1.body)
    assert first["page_scan_count"] == 2
    assert first["count"] == 1
    assert first["incomplete_thread_numbers"] == [2]
    assert first["next_offset"] == 2
    assert first["count_exact"] is False

    response2 = await route.browser_coordination_board(
        project="agent-ssh-gateway", limit=2, offset=2, _identity=identity("master")
    )
    second = json.loads(response2.body)
    assert second["count"] == 1
    assert second["columns"][0]["cards"][0]["number"] == 3
    assert second["next_offset"] is None
    assert second["previous_offset"] == 0


def test_browser_pagination_rejects_out_of_window_query_before_gitea_read(monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth_middleware import require_any_auth

    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[require_any_auth] = lambda: identity("web-ui", "admin")
    called = AsyncMock()
    monkeypatch.setattr(route, "_ReadOnlyGitea", called)
    with TestClient(app) as client:
        for query in ("offset=-1", "offset=500", "offset=oops", "limit=26"):
            response = client.get("/api/coordination/board?project=agent-ssh-gateway&" + query)
            assert response.status_code == 422
    called.assert_not_called()


def test_browser_pagination_controls_are_read_only_and_closed_state_is_visible() -> None:
    from pathlib import Path

    script = Path("app/static/coordination.js").read_text(encoding="utf-8")
    html = Path("app/static/coordination.html").read_text(encoding="utf-8")
    for expected in ('id="previous"', 'id="next"', 'id="page-info"'):
        assert expected in html
    assert 'card.gitea_issue_state === "closed"' in script
    assert "offset:String(targetOffset)" in script
    assert "previous.disabled" in script and "next.disabled" in script
    assert "priorityView(card)" in script and "priorityView(thread)" in script
    assert 'id="thread-priority"' in html
    assert 'id="priority-filter"' in html
    assert 'id="priority-order"' in html
    assert "confirmedPriority(card)" in script
    assert "pageData=null" in script
    assert "innerHTML" not in script
    assert "credentials:\"same-origin\"" in script
