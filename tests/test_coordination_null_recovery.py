"""Bounded recovery of a transient null coordination timeline page."""

import asyncio
from typing import Any

import pytest

from app.coordination_logic import (
    CoordinationOutcomeUnknown,
    _issue_timeline_comment_pages,
    _timeline_comment_pages,
)

ISSUE = {
    "id": 4, "number": 5, "title": "task", "body": "body", "state": "open",
    "updated_at": "2026-11-27T00:00:00Z", "comments": 1,
}
COMMENT = {"id": 51, "type": "comment", "body": "event", "user": {"login": "bot"}}
SERVICES = [{"id": i, "type": "label"} for i in range(1, 51)]


class Client:
    def __init__(self, rows: list[Any], versions: tuple | list = ()) -> None:
        self.rows = iter(rows)
        self.versions = iter(versions)
        self.pages: list[int] = []
        self.reads = 0

    async def list_issue_timeline(
        self, owner: str, repo: str, number: int, *, limit: int, page: int,
    ) -> Any:
        self.pages.append(page)
        return next(self.rows)

    async def get_issue(self, owner: str, repo: str, number: int) -> Any:
        self.reads += 1
        return next(self.versions)


def run(client: Client, issue: dict[str, Any] | None = None, partial: bool = False,
        max_pages: int = 3) -> tuple:
    return asyncio.run(_issue_timeline_comment_pages(
        client, "o", "r", 5, ISSUE if issue is None else issue,
        allow_partial=partial, max_pages=max_pages,
    ))


def test_old_rejects_transient_null() -> None:
    client = Client([None, [COMMENT]])

    async def fetch(page: int) -> Any:
        return await client.list_issue_timeline("o", "r", 5, limit=50, page=page)

    with pytest.raises(CoordinationOutcomeUnknown):
        asyncio.run(_timeline_comment_pages(fetch, allow_partial=False))
    assert client.pages == [1]


@pytest.mark.parametrize("rows,pages", [
    ([None, [COMMENT]], [1, 1]),
    ([SERVICES, None, [COMMENT]], [1, 2, 2]),
])
def test_transient(rows: list[Any], pages: list[int]) -> None:
    client = Client(rows, [ISSUE, ISSUE])
    assert run(client)[:3] == ([COMMENT], False, None)
    assert client.pages == pages and client.reads == 2


@pytest.mark.parametrize("rows,versions", [
    ([None, None], [ISSUE]),
    ([None, SERVICES, None, None], [ISSUE, ISSUE]),
    ([None, [COMMENT]], [ISSUE, {**ISSUE, "updated_at": "changed"}]),
    ([None, []], [ISSUE]),
    ([None], [{**ISSUE, "comments": 2}]),
    ([SERVICES, None, [SERVICES[0]]], [ISSUE]),
])
def test_fail_closed(rows: list[Any], versions: list[dict[str, Any]]) -> None:
    client = Client(rows, versions)
    with pytest.raises(CoordinationOutcomeUnknown):
        run(client)
    assert client.reads <= 2


@pytest.mark.parametrize("issue", [
    {**ISSUE, "comments": None}, {**ISSUE, "comments": True},
    {**ISSUE, "id": None}, {**ISSUE, "updated_at": ""},
])
def test_unknown_identity_no_retry(issue: dict[str, Any]) -> None:
    client = Client([None])
    assert run(client, issue, partial=True)[1:3] == (True, "unverifiable_null_timeline_page")
    assert client.pages == [1] and client.reads == 0


@pytest.mark.parametrize("rows,issue,expected", [
    ([[COMMENT]], ISSUE, [COMMENT]),
    ([None], {**ISSUE, "comments": 0}, []),
])
def test_normal_unchanged(rows: list[Any], issue: dict[str, Any], expected: list) -> None:
    client = Client(rows)
    assert run(client, issue)[:3] == (expected, False, None)
    assert client.pages == [1] and client.reads == 0


@pytest.mark.parametrize("partial", [False, True])
def test_transient_nulls_on_distinct_pages(partial: bool) -> None:
    # Each page has a separate transient provider failure. A successful retry
    # on page 1 must not consume the only recovery opportunity for page 2.
    client = Client([None, SERVICES, None, [COMMENT]], [ISSUE, ISSUE, ISSUE])
    assert run(client, partial=partial)[:3] == ([COMMENT], False, None)
    assert client.pages == [1, 1, 2, 2]
    assert client.reads == 3


def test_scan_wide_retry_budget_is_bounded() -> None:
    pages = [
        [{"id": n, "type": "label"} for n in range(start, start + 50)]
        for start in (1, 51, 101)
    ]
    client = Client([None, pages[0], None, pages[1], None, pages[2], None],
                    [ISSUE, ISSUE, ISSUE])
    assert run(client, partial=True, max_pages=4)[1:4] == (
        True, "unverifiable_null_timeline_page", 4,
    )
    assert client.pages == [1, 1, 2, 2, 3, 3, 4]
    assert client.reads == 3


def test_later_retry_requires_same_issue_version() -> None:
    client = Client([None, SERVICES, None],
                    [ISSUE, {**ISSUE, "updated_at": "changed"}])
    with pytest.raises(CoordinationOutcomeUnknown, match="null"):
        run(client)
    assert client.pages == [1, 1, 2]
    assert client.reads == 2


def test_preview_drift_no_complete_result() -> None:
    client = Client([None, [COMMENT]], [ISSUE, {**ISSUE, "state": "closed"}])
    assert run(client, partial=True)[1:3] == (True, "issue_changed_during_scan")


class PageBoundaryClient:
    """Provider returns null for an empty page at an exact page boundary."""

    def __init__(self, mode: str = "normal") -> None:
        self.mode = mode
        self.issue = ISSUE
        self.calls: list[tuple[int, int]] = []
        self.reads = 0
        self.rows = [*SERVICES[:49], {**COMMENT, "id": 50}]

    async def list_issue_timeline(
        self, owner: str, repo: str, number: int, *, limit: int, page: int,
    ) -> Any:
        self.calls.append((limit, page))
        rows = self.rows
        if limit != 50:
            if self.mode == "persistent_null":
                return None
            if self.mode == "malformed":
                return {"not": "a page"}
            if self.mode == "changed_comment":
                rows = [*rows[:-1], {**rows[-1], "body": "edited"}]
            if self.mode == "missing_comment":
                rows = rows[:-1]
            if self.mode == "duplicate":
                rows = [*rows[:-1], rows[0]]
        start = (page - 1) * limit
        return rows[start:start + limit] or None

    async def get_issue(self, owner: str, repo: str, number: int) -> Any:
        self.reads += 1
        if self.mode == "issue_drift" and self.reads >= 3:
            return {**self.issue, "updated_at": "changed"}
        return self.issue


@pytest.mark.parametrize("partial", [False, True])
def test_counted_terminal_null_repagination(partial: bool) -> None:
    client = PageBoundaryClient()
    result = asyncio.run(_issue_timeline_comment_pages(
        client, "o", "r", 5, ISSUE, allow_partial=partial, max_pages=3,
    ))
    assert result[:3] == ([client.rows[-1]], False, None)
    assert client.calls == [(50, 1), (50, 2), (50, 2), (49, 1), (49, 2)]
    assert client.reads == 3


@pytest.mark.parametrize("mode", [
    "persistent_null", "changed_comment", "missing_comment", "duplicate",
    "issue_drift", "malformed",
])
@pytest.mark.parametrize("partial", [False, True])
def test_repagination_never_accepts_unverified_snapshot(mode: str, partial: bool) -> None:
    client = PageBoundaryClient(mode)
    if partial:
        result = asyncio.run(_issue_timeline_comment_pages(
            client, "o", "r", 5, ISSUE, allow_partial=True, max_pages=3,
        ))
        assert result[:3] == (
            [client.rows[-1]], True, "unverifiable_null_timeline_page",
        )
    else:
        with pytest.raises(CoordinationOutcomeUnknown, match="null"):
            asyncio.run(_issue_timeline_comment_pages(
                client, "o", "r", 5, ISSUE, allow_partial=False, max_pages=3,
            ))
    assert client.calls[:4] == [(50, 1), (50, 2), (50, 2), (49, 1)]
    assert len(client.calls) <= 6


def test_repagination_not_admitted_when_count_is_incomplete() -> None:
    client = PageBoundaryClient()
    client.issue = {**ISSUE, "comments": 2}
    result = asyncio.run(_issue_timeline_comment_pages(
        client, "o", "r", 5, client.issue, allow_partial=True, max_pages=3,
    ))
    assert result[1:3] == (True, "unverifiable_null_timeline_page")
    assert client.calls == [(50, 1), (50, 2), (50, 2)]
    assert client.reads == 1


def test_repagination_respects_page_bound() -> None:
    client = PageBoundaryClient()
    # Exactly 100 events: the initial scan reaches the two-page preview bound
    # without encountering null. It must not broaden that ordinary scan.
    client.rows = [
        *[{"id": n, "type": "label"} for n in range(1, 100)],
        {**COMMENT, "id": 100},
    ]
    result = asyncio.run(_issue_timeline_comment_pages(
        client, "o", "r", 5, ISSUE, allow_partial=True, max_pages=2,
    ))
    assert result[1:3] == (True, "bounded_comment_window")
    assert client.calls == [(50, 1), (50, 2)]
    assert client.reads == 0


def test_repagination_recovers_long_counted_history() -> None:
    client = PageBoundaryClient()
    client.rows = [
        *[{"id": n, "type": "label"} for n in range(1, 100)],
        {**COMMENT, "id": 100},
    ]
    result = asyncio.run(_issue_timeline_comment_pages(
        client, "o", "r", 5, ISSUE, allow_partial=False, max_pages=3,
    ))
    assert result == ([client.rows[-1]], False, None, 6)
    assert client.calls == [
        (50, 1), (50, 2), (50, 3), (50, 3),
        (49, 1), (49, 2), (49, 3),
    ]
