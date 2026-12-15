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


_PRIORITY_NAMES = frozenset({"P0", "P1", "P2", "P3"})
_TITLE_PRIORITY = re.compile(r"^\s*(?:\[(P[0-3])\]|(P[0-3])(?=\s|:|-|$))")


def priority_name_hint(name: str) -> str | None:
    """Recognize canonical and common legacy spellings for conflict checks."""
    normalized = name.strip().upper().removeprefix("PRIORITY/")
    return normalized if normalized in _PRIORITY_NAMES else None


def label_names_conflict(left: str, right: str) -> bool:
    """Compare names for catalog ambiguity, not assignment authority."""
    if left.strip().casefold() == right.strip().casefold():
        return True
    priority = priority_name_hint(left)
    return priority is not None and priority == priority_name_hint(right)


def observed_priority(title: Any, observation: dict[str, Any]) -> dict[str, Any]:
    """Describe only observed assigned labels; a title hint is never authority.

    Canonical names are exact P0-P3. Recognizable legacy variants are surfaced
    as noncanonical rather than silently promoted. A complete observation is
    required; this projection is not a write lease or a catalog attestation.
    """
    match = _TITLE_PRIORITY.match(title) if isinstance(title, str) else None
    hint = (match.group(1) or match.group(2)) if match else None
    result: dict[str, Any] = {
        "priority": None,
        "priority_label_id": None,
        "priority_color": None,
        "priority_state": "unknown",
        "title_priority_hint": hint,
        "legacy_title_only_p0": False,
    }
    if observation.get("labels_complete") is not True:
        return result
    # Validate again for callers projecting a pre-existing thread/card.
    checked = observed_issue_labels(observation)
    if checked["labels_complete"] is not True:
        return result
    candidates = [
        label for label in checked["labels"]
        if priority_name_hint(label["name"]) is not None
    ]
    if not candidates:
        result.update(priority_state="unassigned", legacy_title_only_p0=hint == "P0")
    elif len(candidates) != 1:
        result["priority_state"] = "conflict"
    else:
        label = candidates[0]
        if label["name"] not in _PRIORITY_NAMES:
            result["priority_state"] = "noncanonical"
        elif label["name"] == "P0" and label["color"].removeprefix("#").lower() != "ff0000":
            result["priority_state"] = "invalid_color"
        else:
            result.update(
                priority_state="assigned", priority=label["name"],
                priority_label_id=label["id"], priority_color=label["color"],
            )
    return result
