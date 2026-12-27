"""Single source of truth for diagnostic argv validation (#1119).

Extracted from ``examples/mcp_server/mcp_infra/adapters/gateway.py`` so the
MCP adapter and the server-side ``POST /api/ssh/execute-diagnostic`` route
validate identically. The validator is fail-closed: only a small allowlist
of read-only probes (``--version`` tools, ``python -c`` over a strict AST
subset, ``test`` existence checks, ``jq`` reads) passes.

``python -c`` AST rules are deliberately narrow: ``print(4)`` is allowed,
but ``print(2+2)`` (``ast.Add``) and slices (``ast.Slice``) are denied --
do not expand the expression set without a security review.
"""

from __future__ import annotations

import ast
import os
import re
from typing import Any

DIAGNOSTIC_MAX_ARGS = 8
DIAGNOSTIC_MAX_BYTES = 4096
DIAGNOSTIC_MIN_TIMEOUT_S = 1
DIAGNOSTIC_MAX_TIMEOUT_S = 10
DIAGNOSTIC_DEFAULT_TIMEOUT_S = 5
_DIAGNOSTIC_METACHARS = frozenset("|&;`$<>()*?~#\n\r")
_DIAGNOSTIC_VERSION_TOOLS = frozenset({"uv", "ruff", "mypy", "pytest"})
_DIAGNOSTIC_PYTHON_NAMES = frozenset({"python", "python3"})
_DIAGNOSTIC_SAFE_IMPORTS = frozenset({"sys", "pkgutil", "importlib.metadata", "json", "os.path"})
# SSOT for the jq filter grammar. A filter is a ``|``-separated chain of
# path segments; each segment starts with ``.`` and then any number of
# ``.field`` accesses, ``[N]`` integer indexes and ``[]`` iterators. Field
# names are jq identifiers (``[A-Za-z_][A-Za-z0-9_]*``). Everything else is
# denied by construction: builtins (``env``, ``to_entries``), variables
# (``$ENV``), literals, operators (``//``, ``?``, ``..``, ``@csv``) and
# function calls cannot be expressed in this grammar.
_DIAGNOSTIC_JQ_FIELD = r"[A-Za-z_][A-Za-z0-9_]*"
_DIAGNOSTIC_JQ_SEGMENT = (
    rf"\.(?:{_DIAGNOSTIC_JQ_FIELD}(?:\.{_DIAGNOSTIC_JQ_FIELD}|\[[0-9]+\]|\[\])*"
    rf"|\[[0-9]+\]|\[\])?"
)
_DIAGNOSTIC_JQ_FILTER_RE = re.compile(
    rf"^{_DIAGNOSTIC_JQ_SEGMENT}(?:\s*\|\s*{_DIAGNOSTIC_JQ_SEGMENT})*$"
)
# SSOT for diagnostic python -c validation. The validator resolves import
# aliases (``import json as j``) to their real module before checking any
# name, attribute or call, so these sets are the only place the allow/deny
# rules live. ``open`` is deliberately in NEITHER set: it is not a general
# call, it is permitted only as the sole positional argument of a
# ``json.load`` call (see validate_diagnostic_python_code), and the
# ``_DIAGNOSTIC_DENIED_NAMES`` check below rejects it everywhere else.
_DIAGNOSTIC_ALLOWED_CALLS = frozenset(
    {"print", "len", "str", "int", "float", "bool", "isinstance", "repr"}
)
_DIAGNOSTIC_DENIED_NAMES = frozenset(
    {
        "__import__",
        "eval",
        "exec",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "input",
        "breakpoint",
        "help",
        "memoryview",
        "object",
        "type",
        "super",
        "open",
    }
)


def validate_diagnostic_jq_filter(filter_: str) -> str | None:
    """Return a denial reason unless ``filter_`` is a pure path expression.

    Allowlist only: a ``|``-separated chain of ``.field`` / ``[N]`` / ``[]``
    path segments rooted at ``.``. This permits JSON field extraction from a
    project-relative file and nothing else -- no builtins (``env``,
    ``$ENV.*``, ``input``, ``getpath``, ``to_entries``), no literals, no
    operators, no function calls.
    """
    if not isinstance(filter_, str) or not filter_.strip():
        return "jq filter must be a non-empty string"
    if _DIAGNOSTIC_JQ_FILTER_RE.match(filter_):
        return None
    return "jq filter must be a path expression of field accesses and indexes only"


def validate_diagnostic_relative_path(path: str) -> str | None:
    """Return a denial reason unless ``path`` is a project-relative path."""
    if not path or not isinstance(path, str):
        return "path must be a non-empty string"
    if path.startswith(("/", "~")) or os.path.isabs(path):
        return "absolute paths are not allowed"
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "path must not contain empty, '.' or '..' segments"
    if any(ch in path for ch in _DIAGNOSTIC_METACHARS):
        return "path contains shell metacharacters"
    return None


def validate_diagnostic_python_code(code: str) -> str | None:
    """AST-validate ``python -c`` diagnostic code.

    Only import/print/assignment/expression statements over a small safe
    module set are allowed. ``open`` is permitted only as the sole argument
    of ``json.load`` in read mode with a project-relative path.
    """
    if not isinstance(code, str) or not code.strip():
        return "python -c code must be a non-empty string"
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, ValueError):
        return "python -c code is not valid Python"
    if not tree.body:
        return "python -c code must contain at least one statement"
    # Resolve every import spelling to its real module once: ``import json
    # as j`` binds ``j`` to ``json``; ``from json import load`` binds
    # ``load`` to ``json.load``. All later checks use the resolved module,
    # never the spelling the caller chose.
    imported_names: set[str] = set()
    imported_modules: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if not root.isidentifier() or root.startswith("_"):
                    return f"import {alias.name!r} is not allowed"
                imported_names.add(alias.asname or root)
                imported_modules[alias.asname or root] = alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module not in _DIAGNOSTIC_SAFE_IMPORTS:
                return f"from-import {module!r} is not in the diagnostic allowlist"
            if any(alias.name == "*" for alias in node.names):
                return "star imports are not allowed"
            for alias in node.names:
                imported_names.add(alias.asname or alias.name)
                imported_modules[alias.asname or alias.name] = f"{module}.{alias.name}"
        elif isinstance(node, ast.Expr):
            if not isinstance(node.value, (ast.Call, ast.Constant, ast.Attribute)):
                return "only print/call, constant or attribute expressions are allowed"
        elif isinstance(node, ast.Assign):
            if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                return "only simple name assignments are allowed"
            if node.targets[0].id.startswith("_"):
                return "assignments to private names are not allowed"
        elif isinstance(node, ast.AnnAssign):
            return "annotated assignments are not allowed"
        else:
            return f"statement {type(node).__name__} is not allowed in diagnostics"

    def _check_expr(node: ast.AST) -> str | None:
        if isinstance(node, ast.Attribute):
            # ``X.__version__`` is the one sanctioned dunder read (package
            # availability probe); every other private/dunder access is denied.
            if node.attr.startswith("_") and node.attr != "__version__":
                return "dunder/private attribute access is not allowed"
            if node.attr in {"__version__", "version", "version_info"}:
                # Version probes must root at an imported name, not a bare
                # expression, so `import os; os.__version__`-style tricks
                # cannot escape the import allowlist.
                root: ast.expr = node
                while isinstance(root, ast.Attribute):
                    root = root.value
                if not isinstance(root, ast.Name) or root.id not in imported_names:
                    return "version attribute access must root at an imported name"
            # Plain attribute reads are only allowed on imported names, and
            # only for version probes: arbitrary reads like `os.environ` or
            # `sys.path` leak environment/state and must not be reachable.
            root = node
            while isinstance(root, ast.Attribute):
                root = root.value
            if not isinstance(root, ast.Name) or root.id not in imported_names:
                return "attribute access must root at an imported name"
            if node.attr not in {"__version__", "version", "version_info"}:
                return f"attribute read {node.attr!r} is not allowed"
            # A bare imported Name is the root, not a reference to check.
            if isinstance(node.value, ast.Name):
                return None
            return _check_expr(node.value)
        if isinstance(node, ast.Name):
            if node.id.startswith("_") or node.id in _DIAGNOSTIC_DENIED_NAMES:
                return f"name {node.id!r} is not allowed"
            # Bare module references leak the module object itself; only
            # version probes and sanctioned calls may touch imported names.
            # `from X import name` bindings are covered by the call/attribute
            # checks (bare `version` is a Name, not a module object).
            # `import json as j` / `import sys` binds a module object;
            # `from sys import version` binds `sys.version`, a version probe.
            # Only the former is a bare module reference.
            if node.id in imported_names and any(
                isinstance(stmt, ast.Import)
                and (alias.asname or alias.name.split(".")[0]) == node.id
                for stmt in tree.body
                if isinstance(stmt, ast.Import)
                for alias in stmt.names
            ):
                return f"bare module reference {node.id!r} is not allowed"
            return None
        if isinstance(node, ast.Constant):
            return None
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                if func.id in _DIAGNOSTIC_DENIED_NAMES:
                    return f"call to {func.id!r} is not allowed"
                if func.id not in _DIAGNOSTIC_ALLOWED_CALLS:
                    return f"call to {func.id!r} is not allowed"
            elif isinstance(func, ast.Attribute):
                if func.attr.startswith("_"):
                    return "dunder/private attribute access is not allowed"
                if func.attr not in {"load", "version", "version_info", "get", "keys"}:
                    return f"attribute call {func.attr!r} is not allowed"
                if func.attr in {"get", "keys"} and not isinstance(func.value, ast.Dict):
                    return f"{func.attr}() is only allowed on a dict literal"
                if func.attr in {"get", "keys"}:
                    # Dict-literal receivers do not root at an import; check
                    # the receiver contents and return early.
                    reason = _check_expr(func.value)
                    if reason:
                        return reason
                    for arg in node.args:
                        reason = _check_expr(arg)
                        if reason:
                            return reason
                    for keyword in node.keywords:
                        if keyword.arg is None:
                            return "** unpacking is not allowed"
                        reason = _check_expr(keyword.value)
                        if reason:
                            return reason
                    return None
                # Attribute calls must root at an imported name and resolve
                # (through aliases) to a sanctioned module: ``j.load`` with
                # ``import json as j`` is json.load; a bare ``load`` from a
                # from-import is not an attribute call at all and is denied
                # by the Name branch above.
                call_root: ast.expr = func
                while isinstance(call_root, ast.Attribute):
                    call_root = call_root.value
                if not isinstance(call_root, ast.Name) or call_root.id not in imported_modules:
                    return "attribute call must root at an imported name"
                resolved_module = imported_modules[call_root.id]
                # json.load(open(...)) is the only file-reading pattern.
                if func.attr == "load":
                    if len(node.args) != 1 or node.keywords:
                        return "json.load must take exactly one positional argument"
                    inner = node.args[0]
                    if not (
                        isinstance(inner, ast.Call)
                        and isinstance(inner.func, ast.Name)
                        and inner.func.id == "open"
                    ):
                        return "json.load must read via open()"
                    if len(inner.args) != 1 or inner.keywords:
                        return "open() must take exactly one positional path argument"
                    if not isinstance(inner.args[0], ast.Constant) or not isinstance(
                        inner.args[0].value, str
                    ):
                        return "open() path must be a string literal"
                    path_reason = validate_diagnostic_relative_path(inner.args[0].value)
                    if path_reason:
                        return f"open() path denied: {path_reason}"
                    return None
                if func.attr == "version" and resolved_module != "importlib.metadata":
                    return "only importlib.metadata.version() is allowed"
                if func.attr == "version_info":
                    return "version_info() calls are not allowed"
                if func.attr == "load" and resolved_module != "json":
                    return "only json.load() is allowed"
            else:
                return "unsupported call target"
            for arg in node.args:
                reason = _check_expr(arg)
                if reason:
                    return reason
            for keyword in node.keywords:
                if keyword.arg is None:
                    return "** unpacking is not allowed"
                reason = _check_expr(keyword.value)
                if reason:
                    return reason
            return None
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for elt in node.elts:
                reason = _check_expr(elt)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.Dict):
            for key in node.keys:
                if key is None:
                    return "** unpacking is not allowed"
                reason = _check_expr(key)
                if reason:
                    return reason
            for value in node.values:
                reason = _check_expr(value)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.Subscript):
            reason = _check_expr(node.value)
            if reason:
                return reason
            return _check_expr(node.slice)
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare)):
            for child in ast.iter_child_nodes(node):
                reason = _check_expr(child)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.IfExp):
            for child in (node.test, node.body, node.orelse):
                reason = _check_expr(child)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.JoinedStr):
            for child in node.values:
                reason = _check_expr(child)
                if reason:
                    return reason
            return None
        if isinstance(node, ast.FormattedValue):
            reason = _check_expr(node.value)
            if reason:
                return reason
            if node.format_spec is not None:
                return _check_expr(node.format_spec)
            return None
        return f"expression {type(node).__name__} is not allowed in diagnostics"

    used_names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            continue
        if isinstance(node, ast.Expr):
            reason = _check_expr(node.value)
        elif isinstance(node, ast.Assign):
            reason = _check_expr(node.value)
        else:  # pragma: no cover - statement shapes checked above
            reason = f"statement {type(node).__name__} is not allowed in diagnostics"
        if reason:
            return reason
        used_names.update(n.id for n in ast.walk(node) if isinstance(n, ast.Name))
    unused = imported_names - used_names
    if unused:
        return f"imported name(s) {sorted(unused)!r} are not used in a diagnostic expression"
    return None


def validate_diagnostic_argv(argv: Any, *, timeout_s: Any, stdin: Any) -> str | None:
    """Validate a diagnostic invocation locally; return a denial reason or None."""
    if not isinstance(argv, list) or not argv:
        return "argv must be a non-empty list"
    if any(not isinstance(arg, str) or not arg for arg in argv):
        return "argv entries must be non-empty strings"
    if len(argv) > DIAGNOSTIC_MAX_ARGS:
        return f"argv exceeds {DIAGNOSTIC_MAX_ARGS} arguments"
    total_bytes = sum(len(arg.encode("utf-8")) for arg in argv)
    if total_bytes > DIAGNOSTIC_MAX_BYTES:
        return f"argv exceeds {DIAGNOSTIC_MAX_BYTES} bytes"
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int):
        return "timeout_s must be an integer"
    if not DIAGNOSTIC_MIN_TIMEOUT_S <= timeout_s <= DIAGNOSTIC_MAX_TIMEOUT_S:
        return (
            f"timeout_s must be between {DIAGNOSTIC_MIN_TIMEOUT_S} and {DIAGNOSTIC_MAX_TIMEOUT_S}"
        )
    if stdin != "":
        return "stdin is not allowed for diagnostics"
    root = argv[0]
    if "/" in root or "\\" in root:
        return "argv[0] must be a bare command name, not a path"
    if root in _DIAGNOSTIC_VERSION_TOOLS:
        if argv != [root, "--version"]:
            return f"{root} diagnostics only allow '--version'"
        return None
    if root in _DIAGNOSTIC_PYTHON_NAMES:
        if argv[1:] == ["--version"] or argv[1:] == ["-V"]:
            return None
        if len(argv) == 3 and argv[1] == "-c":
            # Shell metacharacters inside the -c string are inert: the route
            # serializes argv with shlex.join, so the code reaches the shell
            # as a single quoted argument (Gate 1 is quote-aware). The AST
            # validator below is the real guard for the code itself.
            return validate_diagnostic_python_code(argv[2])
        return "python diagnostics only allow '--version', '-V' or '-c <code>'"
    if root == "test":
        if len(argv) == 3 and argv[1] in {"-x", "-e", "-f", "-d"}:
            return validate_diagnostic_relative_path(argv[2])
        return "test diagnostics only allow '-x', '-e', '-f' or '-d' with a relative path"
    if root == "jq":
        rest = argv[1:]
        flags = {"-r", "-c"}
        if rest and rest[0] in flags:
            rest = rest[1:]
        if len(rest) == 2 and rest[0] and not rest[0].startswith("-"):
            reason = validate_diagnostic_jq_filter(rest[0])
            if reason:
                return reason
            return validate_diagnostic_relative_path(rest[1])
        return "jq diagnostics only allow an optional -r/-c flag, a filter and a relative file"
    return f"command {root!r} is not in the diagnostic allowlist"
