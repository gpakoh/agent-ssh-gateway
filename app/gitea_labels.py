"""Strict observation of Gitea assigned label identities (no mutation authority)."""

from __future__ import annotations

import re
from typing import Any


def observed_issue_labels(issue: dict[str, Any]) -> dict[str, Any]:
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
