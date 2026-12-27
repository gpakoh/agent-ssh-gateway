"""Allowlist tests for jq diagnostic filters (#1119).

``jq`` diagnostics may only extract JSON fields from a project-relative
file. The filter grammar is a ``|``-separated chain of ``.field`` / ``[N]``
/ ``[]`` path segments rooted at ``.``; builtins (``env``, ``$ENV``),
literals, operators and function calls are denied by construction.
"""

import pytest

from app.diagnostic_policy import validate_diagnostic_argv, validate_diagnostic_jq_filter

ALLOW_FILTERS = [
    ".",
    ".name",
    ".a.b[0]",
    ".a[]",
    ".a | .b",
    ".a[0] | .b",
    ".a[] | .b[2].c",
    ".a.b | .c.d[3][]",
    ".a[0][1]",
    ".a[0] | .b | .",
]

DENY_FILTERS = [
    "env",
    "$ENV.HOME",
    "$__loc__",
    ". | env",
    "to_entries",
    "input",
    '.a // "x"',
    ".a?",
    "..",
    ".a..b",
    ".a | @csv",
    ".a[0] | .b | length",
    ".a[0] | .b()",
    '.a["x"]',
    ".a[-1]",
    ".a[1.5]",
    ".a + .b",
    ".a || .b",
    'getpath(["a"])',
    'setpath(["a"], 1)',
    "del(.a)",
    "tojson",
    ".a |",
    "| .a",
    ".a | .b |",
    "-r",
    "",
    " ",
]


@pytest.mark.parametrize("filter_", ALLOW_FILTERS)
def test_jq_filter_allowlist_accepts_path_expressions(filter_):
    assert validate_diagnostic_jq_filter(filter_) is None


@pytest.mark.parametrize("filter_", DENY_FILTERS)
def test_jq_filter_allowlist_denies_non_path_expressions(filter_):
    assert validate_diagnostic_jq_filter(filter_) is not None


@pytest.mark.parametrize("filter_", ALLOW_FILTERS)
def test_jq_argv_allowlist_accepts_path_filter_with_relative_file(filter_):
    reason = validate_diagnostic_argv(
        ["jq", "-r", filter_, "data/config.json"], timeout_s=5, stdin=""
    )
    assert reason is None


@pytest.mark.parametrize("filter_", DENY_FILTERS)
def test_jq_argv_allowlist_denies_non_path_filter(filter_):
    reason = validate_diagnostic_argv(
        ["jq", "-r", filter_, "data/config.json"], timeout_s=5, stdin=""
    )
    assert reason is not None


def test_jq_argv_denies_absolute_file_with_valid_filter():
    reason = validate_diagnostic_argv(["jq", ".name", "/etc/passwd"], timeout_s=5, stdin="")
    assert reason is not None


def test_jq_argv_denies_flag_like_filter():
    reason = validate_diagnostic_argv(["jq", "-r", "-c", "data.json"], timeout_s=5, stdin="")
    assert reason is not None
