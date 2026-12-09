"""Shared Gitea-backed Py Coordination threads.

Gitea issues and comments are authoritative; this module stores no secondary
thread state. Coordination markers are data, not executable instructions.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from typing import Any

_MARKER = "py-coordination/v1"
_KEY = re.compile(r"^[a-z0-9][a-z0-9._-]{7,99}$")
_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_HEADER = re.compile(
    r"^<!-- py-coordination/v1 (?:issue|event) key=([a-z0-9._-]+)"
    r"(?: source=([A-Za-z0-9_.-]+))?(?: state=([a-z_]+))?(?: actor=([0-9a-f]{16}))? -->$"
)
_STATES = frozenset({"open", "accepted", "waiting_review", "resolved", "message"})
_TRANSITIONS = {
    "open": frozenset({"accepted", "message"}),
    "accepted": frozenset({"waiting_review", "message"}),
    "waiting_review": frozenset({"accepted", "resolved", "message"}),
    "resolved": frozenset(),
}
_PAGE_SIZE = 50
_MAX_PAGES = 10
# Exhaustive idempotency checks may inspect a larger bounded history than UI
# reads. Never use the truncated UI scan to decide whether a POST is safe.
_WRITE_MAX_PAGES = 100
# Allow one recovery read per affected page, with a small scan-wide budget.
# Never accept null as exhaustion of a nonempty history; a counted terminal
# prefix may be independently scanned once with a different page size.
_TIMELINE_NULL_RETRY_BUDGET = 3


class CoordinationOutcomeUnknown(RuntimeError):
    """A Gitea mutation crossed the call boundary without proven outcome."""


class _NullTimelinePage(CoordinationOutcomeUnknown):
    """Internal failure carrying only the already validated comment prefix."""

    def __init__(self, comments: list[dict[str, Any]], pages_read: int) -> None:
        super().__init__("Gitea timeline returned null with unverified comment history")
        self.comments = comments
        self.pages_read = pages_read


def validate_key(value: str) -> str:
    if not isinstance(value, str) or not _KEY.fullmatch(value):
        raise ValueError("request_key must be 8..100 lowercase alphanumeric/._- characters")
    return value


def validate_project(value: str) -> str:
    if not isinstance(value, str) or not _PROJECT.fullmatch(value):
        raise ValueError("project must be a registered repository name")
    return value


def resolve_coordination_repo(project: str, owner: str, metadata: dict[str, Any]) -> str:
    """Resolve a trusted, case-sensitive Gitea repo; never lowercase its slug.

    Source-controlled registry metadata may explicitly pin a repo distinct
    from the Gateway project_id (e.g. nod-gateway -> gpakoh/NOD_gateway).
    A malformed or cross-owner pin fails closed instead of falling back.
    """
    validate_project(project)
    validate_project(owner)
    if not isinstance(metadata, dict) or metadata.get("type") == "candidate-clone":
        raise ValueError("coordination requires a registered source project")
    configured = metadata.get("gitea_repo")
    if metadata.get("type") == "coordination-only":
        if "root" in metadata or configured != f"{owner}/{project}":
            raise ValueError("Gitea-only coordination repo mapping is not verified")
    if configured is None:
        return project
    if not isinstance(configured, str) or configured.count("/") != 1:
        raise ValueError("registered Gitea repo mapping is invalid")
    configured_owner, repo = configured.split("/", 1)
    if configured_owner != owner:
        raise ValueError("registered Gitea repo owner does not match coordination owner")
    validate_project(repo)
    return repo


def _text(value: str, *, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = value.strip()
    if not value or len(value) > limit or any(ord(c) == 0 for c in value):
        raise ValueError(f"{name} must contain 1..{limit} characters without NUL")
    return value


def _header(*, kind: str, key: str, source: str = "", state: str = "", actor: str = "") -> str:
    return (
        f"<!-- {_MARKER} {kind} key={key}"
        + (f" source={source}" if source else "")
        + (f" state={state}" if state else "")
        + (f" actor={actor}" if actor else "")
        + " -->"
    )


def _parse(body: Any, kind: str) -> dict[str, str] | None:
    if not isinstance(body, str):
        return None
    line = body.split("\n", 1)[0]
    matched = _HEADER.fullmatch(line)
    if matched is None or f" {_MARKER} {kind} " not in line:
        return None
    key, source, state, actor = matched.groups()
    if _KEY.fullmatch(key) is None:
        return None
    if kind == "issue" and (not source or state != "open"):
        return None
    if kind == "event" and (source or state not in _STATES):
        return None
    return {"key": key, "source": source or "", "state": state or "", "actor": actor or ""}


def _observed_issue_labels(issue: dict[str, Any]) -> dict[str, Any]:
    """Project bounded assigned labels, never infer them from an Issue title.

    A missing or malformed collection is unknown, not proof of no labels.
    This is metadata from the observed Gitea issue, not a mutation lease.
    """
    raw = issue.get("labels")
    unknown: dict[str, Any] = {"labels": [], "labels_complete": False}
    if not isinstance(raw, list) or len(raw) > 100:
        return unknown
    labels: list[dict[str, Any]] = []
    seen: set[int] = set()
    for label in raw:
        if not isinstance(label, dict):
            return unknown
        identifier, name, color = label.get("id"), label.get("name"), label.get("color")
        if (
            type(identifier) is not int or identifier <= 0 or identifier in seen
            or not isinstance(name, str) or not 1 <= len(name) <= 128
            or not name.strip() or not name.isprintable()
            or not isinstance(color, str) or not re.fullmatch(r"#?[0-9a-fA-F]{6}", color)
        ):
            return unknown
        seen.add(identifier)
        labels.append({"id": identifier, "name": name, "color": color})
    return {"labels": labels, "labels_complete": True}


def _issue(issue: dict[str, Any]) -> dict[str, Any] | None:
    if issue.get("pull_request") is not None:
        return None
    marker = _parse(issue.get("body"), "issue")
    if marker is None:
        return None
    number = issue.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        return None
    return {
        "number": number,
        "title": issue.get("title", ""),
        "url": issue.get("html_url"),
        "source_project": marker["source"],
        "request_key": marker["key"],
        "created_by": marker["actor"],
        "state": issue.get("state"),
        "updated_at": issue.get("updated_at"),
        **_observed_issue_labels(issue),
    }


async def _pages(
    fetch: Any, *, max_pages: int = _MAX_PAGES, allow_partial: bool = False
) -> tuple[list[dict[str, Any]], bool]:
    """Collect bounded pages; only read-only callers can accept truncation."""
    result: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        rows = await fetch(page)
        if (
            not isinstance(rows, list)
            or len(rows) > _PAGE_SIZE
            or any(not isinstance(row, dict) for row in rows)
        ):
            raise ValueError("Gitea collection returned invalid rows")
        result.extend(rows)
        if len(rows) < _PAGE_SIZE:
            return result, False
    if allow_partial:
        # The last full page might be the end, but we cannot prove that;
        # conservative truncation is preferable to an incorrect claim of completeness.
        return result, True
    raise CoordinationOutcomeUnknown(
        f"collection exceeds bounded {max_pages * _PAGE_SIZE}-row reconciliation window"
    )


async def _timeline_comment_pages(
    fetch: Any, *, max_pages: int = 2, allow_partial: bool = True,
    verified_no_comments: bool = False, page_size: int = _PAGE_SIZE,
) -> tuple[list[dict[str, Any]], bool, str | None, int]:
    """Page Gitea TIMELINE events, then select only ordinary user comments.

    The /issues/{index}/comments API has no documented page/limit cursor.
    The /timeline API does, but includes service events. A page's raw length
    (not the number of comments) determines exhaustion. All event IDs must
    advance monotonically, including events that are not user comments.
    An empty JSON null is accepted only when the independently fetched Gitea
    Issue proves comments=0; otherwise it is incomplete/unknown.
    The strict mutation/close caller may not accept ANY incomplete history.
    """
    comments: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    last_id = 0
    for page in range(1, max_pages + 1):
        rows = await fetch(page)
        if rows is None:
            if verified_no_comments:
                # Gitea may serialize its empty timeline slice as JSON null.
                # Issue.comments=0 independently rules out state-bearing comments.
                rows = []
            elif allow_partial:
                return comments, True, "unverifiable_null_timeline_page", page
            else:
                raise _NullTimelinePage(comments, page)
        if not isinstance(rows, list) or len(rows) > page_size or any(
            not isinstance(row, dict) for row in rows
        ):
            raise ValueError("Gitea timeline returned invalid rows")
        overlap = False
        invalid = False
        out_of_order = False
        fresh = 0
        for row in rows:
            identifier = row.get("id")
            event_type = row.get("type")
            if type(identifier) is not int or identifier < 1 or (
                not isinstance(event_type, str) or not event_type
            ):
                invalid = True
                continue
            if identifier in seen_ids:
                overlap = True
                continue
            if identifier <= last_id:
                out_of_order = True
            seen_ids.add(identifier)
            last_id = identifier
            fresh += 1
            if event_type == "comment":
                if verified_no_comments:
                    # Gitea's independent Issue count contradicts the timeline.
                    invalid = True
                    continue
                user = row.get("user")
                if not isinstance(row.get("body"), str) or (
                    not isinstance(user, dict)
                    or not isinstance(user.get("login"), str)
                    or not user.get("login")
                ):
                    invalid = True
                    continue
                comments.append(row)
        reason: str | None = None
        if invalid:
            reason = "unverifiable_timeline_event"
        elif overlap:
            reason = (
                "non_progressing_comment_cursor" if fresh == 0
                else "overlapping_comment_pages"
            )
        elif out_of_order:
            reason = "non_monotonic_comment_cursor"
        if reason is not None:
            if allow_partial:
                return comments, True, reason, page
            raise CoordinationOutcomeUnknown(
                f"collection exceeds bounded {max_pages * page_size}-row "
                f"reconciliation window or Gitea timeline cursor is invalid ({reason})"
            )
        if len(rows) < page_size:
            return comments, False, None, page
    if allow_partial:
        return comments, True, "bounded_comment_window", max_pages
    raise CoordinationOutcomeUnknown(
        f"collection exceeds bounded {max_pages * page_size}-row reconciliation window"
    )


# Stable, read-only Kanban representation of the authoritative Gitea threads.
# This projection never creates a second status store or treats a merged PR
# as a closed cross-project dependency.
_BOARD_COLUMNS: tuple[tuple[str, str], ...] = (
    ("open", "Входящие"),
    ("accepted", "В работе"),
    ("waiting_review", "Ожидает проверки"),
    ("resolved", "Решено"),
)


def board_from_threads(threads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group a bounded set of verified coordination threads into Kanban columns.

    Ordering follows Gitea's returned issue order. In particular, this does
    not infer completion from Gitea issue state or Git branch/PR status.
    """
    grouped: dict[str, list[dict[str, Any]]] = {state: [] for state, _ in _BOARD_COLUMNS}
    for item in threads:
        status = item.get("coord_state")
        if status not in grouped:
            raise ValueError("Gitea thread has an invalid coordination state")
        grouped[status].append({
            "number": item["number"],
            "title": item["title"],
            "url": item["url"],
            "source_project": item["source_project"],
            "request_key": item["request_key"],
            "updated_at": item["updated_at"],
            "gitea_issue_state": item["state"],
            "labels": item.get("labels", []),
            "labels_complete": item.get("labels_complete", False),
        })
    return [
        {"state": state, "label": label, "count": len(grouped[state]), "cards": grouped[state]}
        for state, label in _BOARD_COLUMNS
    ]


async def list_threads_preview(
    client: Any, owner: str, repo: str
) -> tuple[list[dict[str, Any]], bool]:
    """Read-only bounded sample, explicitly marking a possibly incomplete scan."""
    rows, truncated = await _pages(
        lambda page: client.list_issues(owner, repo, state="all", limit=_PAGE_SIZE, page=page),
        allow_partial=True,
    )
    return [item for row in rows if (item := _issue(row)) is not None], truncated


async def list_threads(client: Any, owner: str, repo: str) -> list[dict[str, Any]]:
    """Exhaustive within a bounded window; fail closed before duplicate writes."""
    rows, _ = await _pages(
        lambda page: client.list_issues(owner, repo, state="all", limit=_PAGE_SIZE, page=page),
        max_pages=_WRITE_MAX_PAGES,
    )
    return [item for row in rows if (item := _issue(row)) is not None]


def _comment_count_mismatch(issue: dict[str, Any], comments: list[dict[str, Any]]) -> bool:
    """Compare the independently reported ordinary-comment count when known."""
    count = issue.get("comments")
    return type(count) is int and count != len(comments)


_ISSUE_VERSION_FIELDS = ("id", "number", "title", "body", "state", "updated_at", "comments")


async def _issue_timeline_comment_pages(
    client: Any, owner: str, repo: str, number: int, issue: dict[str, Any], *,
    max_pages: int = 2, allow_partial: bool = True,
) -> tuple[list[dict[str, Any]], bool, str | None, int]:
    """Retry null reads; independently re-page a counted terminal prefix once."""
    initial_version = tuple(issue.get(key) for key in _ISSUE_VERSION_FIELDS)
    count = issue.get("comments")
    issue_id = issue.get("id")
    updated_at = issue.get("updated_at")
    can_retry = (
        type(count) is int and count > 0
        and type(issue_id) is int and issue_id > 0
        and type(issue.get("number")) is int and issue["number"] == number
        and isinstance(updated_at, str) and bool(updated_at.strip())
    )
    retries = 0
    repeated_null = False

    async def unchanged() -> bool:
        current = await client.get_issue(owner, repo, number)
        return isinstance(current, dict) and tuple(
            current.get(key) for key in _ISSUE_VERSION_FIELDS
        ) == initial_version and type(current.get("comments")) is int and (
            type(current.get("id")) is int and type(current.get("number")) is int
        )

    async def fetch(page: int) -> Any:
        nonlocal retries, repeated_null
        repeated_null = False
        rows = await client.list_issue_timeline(owner, repo, number, limit=_PAGE_SIZE, page=page)
        if rows is not None or not can_retry or retries >= _TIMELINE_NULL_RETRY_BUDGET:
            return rows
        retries += 1
        if not await unchanged():
            return None
        rows = await client.list_issue_timeline(owner, repo, number, limit=_PAGE_SIZE, page=page)
        repeated_null = rows is None
        return rows

    async def recover_terminal_null(
        comments: list[dict[str, Any]], pages_read: int,
    ) -> tuple[list[dict[str, Any]], bool, str | None, int] | None:
        # A null may represent an empty page after an exactly full page.
        # Neither the null nor the Issue count alone proves exhaustion.
        # Only a second complete, normal scan of the same comments can do so.
        if (
            not repeated_null or not can_retry or pages_read < 2
            or len(comments) != count or not await unchanged()
        ):
            return None
        prefix = copy.deepcopy(comments)
        page_size = _PAGE_SIZE - 1

        async def fetch_alternate(page: int) -> Any:
            return await client.list_issue_timeline(
                owner, repo, number, limit=page_size, page=page,
            )

        try:
            alternate, truncated, _, alternate_pages = await _timeline_comment_pages(
                fetch_alternate, max_pages=min(max_pages, pages_read + 1),
                allow_partial=True, page_size=page_size,
            )
        except ValueError:
            # Malformed alternate responses cannot replace the original
            # incomplete observation or authorize a strict operation.
            return None
        if truncated or alternate != prefix or not await unchanged():
            return None
        return alternate, False, None, pages_read + alternate_pages

    try:
        result = await _timeline_comment_pages(
            fetch, max_pages=max_pages, allow_partial=allow_partial,
            verified_no_comments=type(count) is int and count == 0,
        )
    except _NullTimelinePage as exc:
        recovered = await recover_terminal_null(exc.comments, exc.pages_read)
        if recovered is not None:
            return recovered
        raise
    comments, truncated, incomplete_reason, pages_read = result
    if truncated and incomplete_reason == "unverifiable_null_timeline_page":
        recovered = await recover_terminal_null(comments, pages_read)
        if recovered is not None:
            return recovered
    if retries and not truncated:
        reason = None
        if type(count) is not int or count != len(comments):
            reason = "comment_count_mismatch"
        elif not await unchanged():
            reason = "issue_changed_during_scan"
        if reason is not None:
            if allow_partial:
                return comments, True, reason, pages_read
            raise CoordinationOutcomeUnknown(f"Recovered timeline is unverifiable ({reason})")
    return result


async def preview_thread_state(
    client: Any, owner: str, repo: str, number: int
) -> tuple[str | None, bool]:
    """Read-only, bounded board projection; never infer state from a partial history.

    Full issue/comment history remains mandatory for writes, close receipts and
    explicit thread reads. A very long or non-progressing comments collection
    must not break the entire read-only inbox.
    """
    issue = await client.get_issue(owner, repo, number)
    if _issue(issue) is None:
        raise ValueError("issue is not a Py Coordination thread")
    comments, truncated, _reason, _pages_read = await _issue_timeline_comment_pages(
        client, owner, repo, number, issue,
    )
    if truncated or _comment_count_mismatch(issue, comments):
        return None, True
    trusted_identity = await client.get_user()
    trusted_login = trusted_identity.get("login")
    if not isinstance(trusted_login, str) or not trusted_login:
        raise ValueError("Gitea coordination service identity is unavailable")
    state = "open"
    for comment in comments:
        author = (comment.get("user") or {}).get("login")
        marker = _parse(comment.get("body", ""), "event") if author == trusted_login else None
        if marker is not None and marker["state"] != "message":
            state = marker["state"]
    return state, False


_HISTORY_DISPLAY_MAX_ENTRIES = 50
_HISTORY_DISPLAY_MAX_CHARS = 16000


def _history_window(
    history: list[dict[str, Any]], index: int, end: int,
) -> tuple[list[dict[str, Any]], tuple[int, int] | None]:
    """Walk older observed comments without skipping oversized body prefixes."""
    tail: list[dict[str, Any]] = []
    budget = _HISTORY_DISPLAY_MAX_CHARS
    while index >= 0 and len(tail) < _HISTORY_DISPLAY_MAX_ENTRIES:
        entry = history[index]
        body = entry["body"]
        if end > budget and tail:
            break
        start = max(0, end - budget)
        if start or end != len(body):
            tail.append({
                **entry, "body": body[start:end], "body_truncated": True,
                "body_start": start, "body_end": end, "body_total_chars": len(body),
            })
        else:
            tail.append(entry)
        budget -= end - start
        if start:
            end = start
            break
        index -= 1
        if index >= 0:
            end = len(history[index]["body"])
    return list(reversed(tail)), (index, end) if index >= 0 else None


def _close_digests(
    issue: dict[str, Any], comments: list[dict[str, Any]],
) -> tuple[str, str]:
    """Exactly the same digest for exhaustive mutation and reviewed reads."""
    content = {
        "issue": {key: issue.get(key) for key in ("id", "number", "title", "body", "pull_request")},
        "comments": [
            {key: comment.get(key) for key in ("id", "body", "created_at", "updated_at")}
            | {"author": (comment.get("user") or {}).get("login")}
            for comment in comments
        ],
    }

    def digest(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    content_sha = digest(content)
    return content_sha, digest({
        "content": content_sha, "state": issue.get("state"),
        "updated_at": issue.get("updated_at"),
    })


def _review_signature(key: bytes, position: str) -> str:
    return hmac.new(key, ("coord-review-v1:" + position).encode("ascii"), hashlib.sha256).hexdigest()


async def open_thread(
    client: Any, owner: str, repo: str, number: int, *, allow_partial: bool = False,
    recent_preview: bool = False, history_cursor: str | None = None,
    review_key: bytes | None = None,
) -> dict[str, Any]:
    """Read an exact thread; allow a bounded, explicitly incomplete read-only preview.

    MCP recent_preview scans at most ten pages and compacts long discussions.
    Ordinary navigation never grants a close lease for omitted evidence.
    An explicit authenticated review chain issues a separate receipt only
    after traversal of the entire unchanged observed snapshot. This proves
    page issuance, not a person's comprehension or authorization.
    Mutations always use the exhaustive default scan and exact state digest.
    """
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("issue_number must be positive")
    cursor_match = None
    review = isinstance(history_cursor, str) and (
        history_cursor == "review" or history_cursor.startswith("review:")
    )
    if history_cursor is not None:
        if not allow_partial or not recent_preview or not isinstance(history_cursor, str):
            raise ValueError("invalid history cursor")
        position = history_cursor
        if review:
            if review_key is None or len(review_key) < 32:
                raise ValueError("authenticated review key unavailable")
            if history_cursor != "review":
                match = re.fullmatch(
                    r"review:([0-9a-f]{64}:[0-9]{1,3}:[0-9]{1,10}):([0-9a-f]{64})",
                    history_cursor,
                )
                if match is None or not hmac.compare_digest(
                    _review_signature(review_key, match[1]), match[2]
                ):
                    raise ValueError("invalid review cursor")
                position = match[1]
        if position != "review":
            cursor_match = re.fullmatch(r"([0-9a-f]{64}):([0-9]{1,3}):([0-9]{1,10})", position)
            if cursor_match is None:
                raise ValueError("invalid history cursor")
    issue = await client.get_issue(owner, repo, number)
    item = _issue(issue)
    if item is None:
        raise ValueError("issue is not a Py Coordination thread")
    if recent_preview and not allow_partial:
        raise ValueError("recent preview is read-only")
    if allow_partial:
        # Keep a snapshot rather than relying on a mutable provider object.
        initial_version = tuple(issue.get(key) for key in _ISSUE_VERSION_FIELDS)
        comments, truncated, incomplete_reason, pages_read = await _issue_timeline_comment_pages(
            client, owner, repo, number, issue,
            max_pages=_MAX_PAGES if recent_preview else 2,
        )
        if not truncated and _comment_count_mismatch(issue, comments):
            truncated = True
            incomplete_reason = "comment_count_mismatch"
        if recent_preview and not truncated:
            current = await client.get_issue(owner, repo, number)
            if tuple(current.get(key) for key in _ISSUE_VERSION_FIELDS) != initial_version:
                truncated = True
                incomplete_reason = "issue_changed_during_scan"
        item["history_incomplete_reason"] = incomplete_reason
        item["history_pages_scanned"] = pages_read
    else:
        # Mutations require ALL timeline pages, not 50 filtered comments.
        comments, truncated, _reason, _pages_read = await _issue_timeline_comment_pages(
            client, owner, repo, number, issue,
            max_pages=_WRITE_MAX_PAGES,
            allow_partial=False,
        )
        if _comment_count_mismatch(issue, comments):
            raise CoordinationOutcomeUnknown(
                "Gitea issue comment count does not match the complete timeline"
            )
    trusted_identity = await client.get_user()
    trusted_login = trusted_identity.get("login")
    if not isinstance(trusted_login, str) or not trusted_login:
        raise ValueError("Gitea coordination service identity is unavailable")
    history: list[dict[str, Any]] = []
    for comment in comments:
        body = comment.get("body", "")
        author = (comment.get("user") or {}).get("login")
        marker = _parse(body, "event") if author == trusted_login else None
        state = marker["state"] if marker else None
        history.append(
            {
                "id": comment.get("id"),
                "body": body.split("\n", 1)[-1] if marker else body,
                "state": state,
                "request_key": marker["key"] if marker else None,
                "caller": marker["actor"] if marker else None,
                "created_at": comment.get("created_at"),
                "author": author,
            }
        )
    if recent_preview:
        item["history_scan_complete"] = not truncated
        last_id = history[-1]["id"] if history else None
        item["history_last_scanned_event_id"] = last_id
        trusted = next((entry for entry in reversed(history) if entry["request_key"] is not None), None)
        item["history_last_scanned_trusted_event_id"] = trusted["id"] if trusted else None
        if not truncated:
            item["history_latest_event_id"] = last_id
            item["history_latest_trusted_event_id"] = trusted["id"] if trusted else None
            item["history_latest_trusted_event"] = (
                {
                    "id": trusted["id"],
                    "state": trusted["state"],
                    "request_key": trusted["request_key"],
                    "created_at": trusted["created_at"],
                    "authorizes_mutation": False,
                }
                if trusted else None
            )
        original_count = len(history)
        # Only a complete observed scan may anchor a continuation. Bind the
        # cursor to repository, issue metadata, writer identity and raw comments
        # (including edits not reflected in the issue's updated_at timestamp).
        snapshot = None
        if not truncated:
            snapshot = hashlib.sha256(json.dumps(
                [owner, repo, number, initial_version, trusted_login, comments],
                sort_keys=True, separators=(",", ":"),
            ).encode()).hexdigest()
        item["history_older_cursor"] = None
        if review:
            item["history_review_complete"] = False
            item["history_review_cursor"] = None
            # Review is distinct from ordinary navigation. Never begin or
            # continue a review on an unproven snapshot.
            if snapshot is None or type(issue.get("comments")) is not int:
                raise ValueError("review cursor requires complete counted history scan; reopen issue")
        if cursor_match is not None:
            if snapshot is None or cursor_match[1] != snapshot:
                raise ValueError("history cursor is stale or scan is incomplete; reopen issue")
            index, end = int(cursor_match[2]), int(cursor_match[3])
            if index >= original_count or end > len(history[index]["body"]) or (
                end == 0 and history[index]["body"]
            ):
                raise ValueError("invalid history cursor position")
        else:
            index = original_count - 1
            end = len(history[index]["body"]) if index >= 0 else 0
        # Preserve full review only when it fits the display budget. Explicit navigation
        # is always read-only, even if the selected window fits in one page.
        exceeds_display_budget = (
            original_count > _HISTORY_DISPLAY_MAX_ENTRIES
            or sum(len(entry["body"]) for entry in history) > _HISTORY_DISPLAY_MAX_CHARS
        )
        if (
            review or cursor_match is not None or truncated or item["history_pages_scanned"] > 2
            or exceeds_display_budget
        ):
            # State-bearing evidence is taken from the complete snapshot, not
            # from the displayed slice. Only the final signed review page
            # may expose that separate review observation.
            resolution = next(
                (entry for entry in reversed(history) if entry["state"] not in (None, "message")),
                None,
            ) if review else None
            history, older = _history_window(history, index, end)
            if older is not None and snapshot is not None:
                position = f"{snapshot}:{older[0]}:{older[1]}"
                item["history_older_cursor"] = position
                if review and review_key is not None:
                    item["history_review_cursor"] = (
                        f"review:{position}:{_review_signature(review_key, position)}"
                    )
            elif review and snapshot is not None:
                item["history_review_complete"] = True
                item["review_coord_state"] = resolution["state"] if resolution else "open"
                if resolution is not None and resolution["state"] == "resolved" and issue.get("state") == "open":
                    _, state_sha = _close_digests(issue, comments)
                    item["review_close_state_sha256"] = state_sha
                    item["review_resolution_event_id"] = resolution["id"]
            if cursor_match is not None or len(history) != original_count or any(
                entry.get("body_truncated") for entry in history
            ):
                if not truncated:
                    item["history_incomplete_reason"] = "bounded_history_display"
                truncated = True
        item["history_display_omitted_count"] = original_count - len(history)
        # A trusted handoff can sit outside the bounded display window behind
        # ordinary comments. Preserve a short, explicitly truncated tail only
        # when the complete observed scan established its latest identity.
        # Never duplicate a fully displayed body or grant a close lease.
        if item["history_scan_complete"] and trusted is not None and not any(
            entry["id"] == trusted["id"] and not entry.get("body_truncated")
            for entry in history
        ):
            body = trusted["body"]
            item["history_latest_trusted_event"].update({
                "body_preview": body[-2000:],
                "body_preview_truncated": len(body) > 2000,
                "body_total_chars": len(body),
            })
    item["history"] = history
    item["history_truncated"] = truncated
    item["coord_state"] = (
        None if truncated else next(
            (entry["state"] for entry in reversed(history) if entry["state"] not in (None, "message")),
            "open",
        )
    )
    if truncated:
        # No authoritative final state and NO close-state/content hashes: a
        # mutation can only use the exhaustive, fail-closed default path.
        return item
    # Closing changes state/updated_at, so retain a separate content digest
    # for post-write checks.
    item["close_content_sha256"], item["close_state_sha256"] = _close_digests(issue, comments)
    return item


def _same_issue_payload(
    raw: dict[str, Any], *, title: str, source_project: str, request_key: str, text: str
) -> bool:
    if raw.get("title") != title:
        return False
    body = raw.get("body")
    if not isinstance(body, str):
        return False
    marker = _parse(body, "issue")
    return (
        marker is not None
        and marker["key"] == request_key
        and marker["source"] == source_project
        and body.partition("\n")[2] == text
    )


def _same_event_payload(entry: dict[str, Any], *, state: str, text: str) -> bool:
    # Caller fingerprint is audit identity from the ORIGINAL write. Session
    # rotation/new chats must not invalidate idempotent replay of the same key.
    return entry["state"] == state and entry["body"] == text


async def create_thread(
    client: Any, owner: str, repo: str, *,
    source_project: str, title: str, body: str, request_key: str, actor: str = ""
) -> dict[str, Any]:
    source_project = validate_project(source_project)
    title = _text(title, name="title", limit=160)
    body = _text(body, name="body", limit=6000)
    request_key = validate_key(request_key)
    existing = [x for x in await list_threads(client, owner, repo) if x["request_key"] == request_key]
    if existing:
        if len(existing) != 1:
            raise CoordinationOutcomeUnknown("request_key matches more than one Gitea issue")
        previous = await client.get_issue(owner, repo, existing[0]["number"])
        if not _same_issue_payload(
            previous, title=title, source_project=source_project,
            request_key=request_key, text=body,
        ):
            raise ValueError("request_key reused with different issue content")
        return {"thread": existing[0], "created": False}
    payload = _header(kind="issue", key=request_key, source=source_project, state="open", actor=actor) + "\n" + body
    try:
        result = await client.create_coord_issue(owner, repo, title=title, body=payload)
    except (PermissionError, ValueError):
        raise
    except Exception as exc:
        # Network errors and unreadable success bodies may mean the issue was
        # created. Reconcile by idempotency marker; never blindly replay POST.
        try:
            found = [x for x in await list_threads(client, owner, repo) if x["request_key"] == request_key]
            if len(found) == 1:
                observed = await client.get_issue(owner, repo, found[0]["number"])
                if _same_issue_payload(
                    observed, title=title, source_project=source_project,
                    request_key=request_key, text=body,
                ):
                    return {"thread": found[0], "created": True, "reconciled": True}
        except Exception:
            pass
        raise CoordinationOutcomeUnknown("issue write outcome uncertain; do not replay with a new key") from exc
    item = _issue(result)
    if item is None or not _same_issue_payload(
        result, title=title, source_project=source_project,
        request_key=request_key, text=body,
    ):
        raise CoordinationOutcomeUnknown("issue created but result could not be verified")
    return {"thread": item, "created": True}


async def write_event(
    client: Any, owner: str, repo: str, number: int, *,
    text: str, request_key: str, state: str, actor: str = ""
) -> dict[str, Any]:
    text = _text(text, name="message", limit=6000)
    request_key = validate_key(request_key)
    if state not in _STATES:
        raise ValueError("unknown coordination state")
    thread = await open_thread(client, owner, repo, number)
    existing = [e for e in thread["history"] if e["request_key"] == request_key]
    if existing:
        if len(existing) != 1 or not _same_event_payload(existing[0], state=state, text=text):
            raise ValueError("request_key reused with different event content")
        return {"number": number, "event": existing[0], "created": False}
    if state not in _TRANSITIONS.get(thread["coord_state"], frozenset()):
        raise ValueError("invalid coordination state transition")
    # A proposed resolution is still a comment: the creator must confirm
    # evidence before a Gitea issue is closed by an authorized owner.
    payload = _header(kind="event", key=request_key, state=state, actor=actor) + "\n" + text
    try:
        result = await client.create_coord_comment(owner, repo, number, body=payload)
    except (PermissionError, ValueError):
        raise
    except Exception as exc:
        try:
            refreshed = await open_thread(client, owner, repo, number)
            found = [e for e in refreshed["history"] if e["request_key"] == request_key]
            if len(found) == 1 and _same_event_payload(found[0], state=state, text=text):
                return {"number": number, "event": found[0], "created": True, "reconciled": True}
        except Exception:
            pass
        raise CoordinationOutcomeUnknown("comment write outcome uncertain; do not replay with a new key") from exc
    marker = _parse(result.get("body"), "event")
    if (
        marker is None or marker["key"] != request_key or marker["state"] != state
        or result.get("body", "").partition("\n")[2] != text
    ):
        raise CoordinationOutcomeUnknown("comment created but result could not be verified")
    return {"number": number, "event_id": result.get("id"), "created": True, "state": state}
