"""Tests for workspace file write/edit tools."""

from __future__ import annotations

import stat

import pytest

from app.workspace.edit import (
    ParentMissingError,
    PatchError,
    WriteError,
    _exact_read,
    _make_diff,
    _symlink_safe_preflight,
    project_apply_patch,
    project_file_edit,
    project_file_write,
)
from app.workspace.models import ProjectInfo
from app.workspace.policy import SymlinkEscapeError, WorkspacePolicyError
from app.workspace.registry import WorkspaceRegistry


@pytest.fixture
def edit_workspace(tmp_path):
    """Create a workspace with writable files."""
    project = tmp_path / "edit-project"
    project.mkdir()

    (project / "src").mkdir()
    (project / "src" / "main.py").write_text("def main():\n    pass\n")
    (project / "src" / "utils.py").write_text("# utils\n\ndef helper():\n    return 42\n")
    (project / "README.md").write_text("# Edit Project\n")
    (project / "large.txt").write_text("x" * 2_000_000)  # > 1MB
    (project / ".env").write_text("SECRET=abc\n")

    allowed_roots = [tmp_path]
    projects = {
        "edit-project": ProjectInfo(
            project_id="edit-project",
            root=project,
            type="python",
            description="Test project",
            tags=["test"],
        ),
    }
    registry = WorkspaceRegistry(
        projects=projects,
        allowed_roots=allowed_roots,
        granted_scopes={"project:read", "project:write"},
    )

    return {"tmp_path": tmp_path, "project": project, "registry": registry}


@pytest.mark.parametrize("operation", ["write", "edit", "patch"])
def test_candidate_writer_refuses_held_directory_interlock(tmp_path, operation):
    """A separate process holds the same candidate inode, not a mock lock."""
    import os
    import subprocess
    import sys

    root = tmp_path / ".mcp-candidate-clones" / "candidate-edit-test"
    root.mkdir(parents=True)
    target = root / "README.md"
    target.write_text("before\n")
    registry = WorkspaceRegistry(
        {"alias": ProjectInfo(project_id="alias", root=root, type="candidate-clone",
                              description="test", tags=[])},
        [tmp_path], granted_scopes={"project:read", "project:write"},
    )
    def mutate():
        if operation == "write":
            return project_file_write("alias", "README.md", "after\n", registry=registry)
        if operation == "edit":
            return project_file_edit("alias", "README.md", "before", "after", registry=registry)
        return project_apply_patch(
            "alias", "README.md",
            "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-before\n+after\n",
            registry=registry,
        )

    code = (
        "import fcntl,os,sys;"
        "fd=os.open(sys.argv[1],os.O_RDONLY|os.O_DIRECTORY);"
        "fcntl.flock(fd,fcntl.LOCK_EX);"
        "print('locked',flush=True);sys.stdin.read()"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, os.fspath(root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        import select

        assert child.stdout is not None
        assert select.select([child.stdout], [], [], 5)[0]
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(WorkspacePolicyError, match="candidate maintenance"):
            mutate()
        assert target.read_text() == "before\n"
        assert sorted(p.name for p in root.iterdir()) == ["README.md"]
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=5)
        if child.stdout is not None:
            child.stdout.close()
    mutate()
    assert target.read_text() == "after\n"


# ── Shared helper tests ──────────────────────────────────────────


class TestSymlinkSafePreflight:
    def test_rejects_symlink_target(self, edit_workspace):
        project = edit_workspace["project"]
        link = project / "link.py"
        link.symlink_to(project / "src" / "main.py")
        with pytest.raises(SymlinkEscapeError, match="Symlink"):
            _symlink_safe_preflight(link, project)

    def test_rejects_symlink_parent(self, edit_workspace):
        project = edit_workspace["project"]
        link_dir = project / "link_dir"
        link_dir.symlink_to(project / "src")
        target = link_dir / "main.py"
        with pytest.raises(SymlinkEscapeError, match="Symlink"):
            _symlink_safe_preflight(target, project)

    def test_accepts_normal_path(self, edit_workspace):
        project = edit_workspace["project"]
        target = project / "src" / "main.py"
        _symlink_safe_preflight(target, project)  # no raise


class TestExactRead:
    def test_reads_file(self, edit_workspace):
        project = edit_workspace["project"]
        content, size = _exact_read(project / "README.md", max_bytes=100_000)
        assert "# Edit Project" in content

    def test_rejects_large_file(self, edit_workspace):
        project = edit_workspace["project"]
        with pytest.raises(WorkspacePolicyError, match="exceeds maximum"):
            _exact_read(project / "large.txt", max_bytes=1_000_000)

    def test_rejects_hidden_file(self, edit_workspace):
        project = edit_workspace["project"]
        # .env is hidden but _exact_read doesn't check that (policy does)
        content, size = _exact_read(project / ".env", max_bytes=100_000)
        assert "SECRET=abc" in content


class TestMakeDiff:
    def test_diff_contains_change(self):
        diff = _make_diff("old line\n", "new line\n", "test.py")
        assert "-old line" in diff
        assert "+new line" in diff
        assert "test.py" in diff

    def test_empty_diff_when_same(self):
        diff = _make_diff("same\n", "same\n", "test.py")
        assert diff == ""


# ── project_file_write tests ─────────────────────────────────────


class TestFileWrite:
    def test_creates_new_file(self, edit_workspace):
        result = project_file_write(
            "edit-project",
            "new_file.txt",
            "hello world",
            registry=edit_workspace["registry"],
        )
        assert result["path"] == "new_file.txt"
        assert result["size"] == 11
        assert result["encoding"] == "utf-8"
        assert result["post_write"]["path"] == "new_file.txt"
        assert result["post_write"]["file_exists"] is True
        assert result["post_write"]["current_hash"] == result["post_write"]["expected_hash"]
        assert result["post_write"]["verified"] is True
        assert (edit_workspace["project"] / "new_file.txt").read_text() == "hello world"

    def test_overwrites_existing(self, edit_workspace):
        project_file_write(
            "edit-project",
            "README.md",
            "# New README\n",
            registry=edit_workspace["registry"],
        )
        content = (edit_workspace["project"] / "README.md").read_text()
        assert content == "# New README\n"

    def test_missing_parent_fails_closed_by_default(self, edit_workspace):
        project = edit_workspace["project"]
        with pytest.raises(ParentMissingError, match="Parent directory does not exist"):
            project_file_write(
                "edit-project",
                "generated/nested/file.txt",
                "content",
                registry=edit_workspace["registry"],
            )
        assert not (project / "generated").exists()

    def test_create_parents_builds_bounded_chain_and_reports_receipt(self, edit_workspace):
        project = edit_workspace["project"]
        result = project_file_write(
            "edit-project",
            "generated/nested/file.txt",
            "content",
            registry=edit_workspace["registry"],
            create_parents=True,
        )
        assert (project / "generated" / "nested" / "file.txt").read_text() == "content"
        assert result["parent_creation"] == {
            "requested": True,
            "created": ["generated", "generated/nested"],
            "verified": True,
        }
        assert result["post_write"]["verified"] is True

    def test_create_parents_rejects_excessive_depth_before_mutation(self, edit_workspace):
        project = edit_workspace["project"]
        parents = [f"p{i}" for i in range(17)]
        relative_path = "/".join([*parents, "file.txt"])
        with pytest.raises(WriteError, match="depth exceeds maximum"):
            project_file_write(
                "edit-project",
                relative_path,
                "content",
                registry=edit_workspace["registry"],
                create_parents=True,
            )
        assert not (project / "p0").exists()

    def test_create_parents_rejects_oversized_component_before_mutation(self, edit_workspace):
        project = edit_workspace["project"]
        too_long = "x" * 256
        with pytest.raises(WriteError, match="component exceeds maximum"):
            project_file_write(
                "edit-project",
                f"{too_long}/file.txt",
                "content",
                registry=edit_workspace["registry"],
                create_parents=True,
            )
        assert list(project.glob("x*")) == []

    def test_create_parents_rejects_broken_symlink_parent(self, edit_workspace):
        project = edit_workspace["project"]
        broken = project / "generated"
        broken.symlink_to(project / "does-not-exist", target_is_directory=True)
        with pytest.raises(SymlinkEscapeError):
            project_file_write(
                "edit-project",
                "generated/file.txt",
                "content",
                registry=edit_workspace["registry"],
                create_parents=True,
            )
        assert broken.is_symlink()

    def test_create_parents_keeps_traversal_policy_fail_closed(self, edit_workspace):
        project = edit_workspace["project"]
        with pytest.raises(WorkspacePolicyError, match="traversal"):
            project_file_write(
                "edit-project",
                "generated/../escape.txt",
                "content",
                registry=edit_workspace["registry"],
                create_parents=True,
            )
        assert not (project / "generated").exists()
        assert not (edit_workspace["tmp_path"] / "escape.txt").exists()

    def test_content_exceeds_max_bytes(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError, match="exceeds maximum"):
            project_file_write(
                "edit-project",
                "big.txt",
                "x" * 2_000_001,
                max_bytes=2_000_000,
                registry=edit_workspace["registry"],
            )

    def test_binary_rejected(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError, match="Binary"):
            project_file_write(
                "edit-project",
                "bin.txt",
                "hello\x00world",
                registry=edit_workspace["registry"],
            )

    def test_to_directory_rejected(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError, match="directory"):
            project_file_write(
                "edit-project",
                "src",
                "content",
                registry=edit_workspace["registry"],
            )

    def test_hidden_path_rejected(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError):
            project_file_write(
                "edit-project",
                ".env",
                "NEW_SECRET=xyz\n",
                registry=edit_workspace["registry"],
            )

    def test_traversal_rejected(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError):
            project_file_write(
                "edit-project",
                "../escape.txt",
                "content",
                registry=edit_workspace["registry"],
            )

    def test_symlink_target_rejected(self, edit_workspace):
        project = edit_workspace["project"]
        link = project / "link.py"
        link.symlink_to(project / "src" / "main.py")
        with pytest.raises(SymlinkEscapeError):
            project_file_write(
                "edit-project",
                "link.py",
                "new content",
                registry=edit_workspace["registry"],
            )

    def test_tmp_symlink_attack_prevented(self, edit_workspace, tmp_path):
        """A pre-existing {target}.tmp symlink must not be followed."""
        project = edit_workspace["project"]
        target = project / "safe.txt"
        outside = tmp_path / "outside_target.txt"

        # Attacker places a symlink named after the old predictable temp
        old_tmp = project / "safe.txt.tmp"
        old_tmp.symlink_to(outside)

        result = project_file_write(
            "edit-project",
            "safe.txt",
            "safe content",
            registry=edit_workspace["registry"],
        )

        assert result["path"] == "safe.txt"
        assert result["size"] == 12
        # The write must go to the real target, not follow the symlink
        assert target.read_text() == "safe content"
        # Outside file must NOT have been created or modified
        assert not outside.exists()

    def test_atomic_write_temp_collision_deterministic(self, edit_workspace, monkeypatch):
        """Pre-existing temp with a known UUID must not be deleted or followed."""
        project = edit_workspace["project"]
        outside = project / "outside.txt"
        outside.write_text("original")

        known_hex = "known_hex_00001"
        monkeypatch.setattr(
            "uuid.uuid4",
            lambda: type("FakeUUID", (), {"hex": known_hex})(),
        )
        # Pre-create the exact temp name our code will generate
        tmp_name = "doc.txt." + known_hex + ".tmp"
        tmp_path = project / tmp_name
        tmp_path.symlink_to(outside)

        with pytest.raises(WriteError, match="Write failed"):
            project_file_write(
                "edit-project",
                "doc.txt",
                "new content",
                registry=edit_workspace["registry"],
            )

        # Outside file must retain original content (symlink not followed)
        assert outside.read_text() == "original"
        # Pre-existing temp must NOT have been cleaned up
        assert tmp_path.is_symlink()

    def test_atomic_write_preserves_file_permissions(self, edit_workspace):
        """Regression: rewriting a file must keep its permission bits.

        The old _atomic_write created the temp with a fixed 0o644 and
        os.replace()d it over the target, so an executable script
        (0755) or a private config (0600) silently became world-readable
        0644 after an edit.
        """
        project = edit_workspace["project"]

        for mode in (0o755, 0o600):
            target = project / f"perms_{mode:o}.sh"
            target.write_text("#!/bin/sh\necho hi\n")
            target.chmod(mode)
            assert stat.S_IMODE(target.stat().st_mode) == mode

            result = project_file_write(
                "edit-project",
                target.name,
                "#!/bin/sh\necho updated\n",
                registry=edit_workspace["registry"],
            )
            assert result["size"] == len("#!/bin/sh\necho updated\n")
            assert stat.S_IMODE(target.stat().st_mode) == mode


# ── project_file_edit tests ──────────────────────────────────────


class TestFileEdit:
    def test_replaces_first_occurrence(self, edit_workspace):
        result = project_file_edit(
            "edit-project",
            "src/main.py",
            "def main():",
            "def entry():",
            registry=edit_workspace["registry"],
        )
        assert result["replaced"] is True
        assert result["post_write"]["path"] == "src/main.py"
        assert result["post_write"]["file_exists"] is True
        assert result["post_write"]["current_hash"] == result["post_write"]["expected_hash"]
        assert result["post_write"]["verified"] is True
        assert "def entry():" in (edit_workspace["project"] / "src" / "main.py").read_text()

    def test_empty_old_string(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError, match="must not be empty"):
            project_file_edit(
                "edit-project",
                "src/main.py",
                "",
                "new",
                registry=edit_workspace["registry"],
            )

    def test_old_string_not_found(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError, match="not found"):
            project_file_edit(
                "edit-project",
                "src/main.py",
                "nonexistent string",
                "new",
                registry=edit_workspace["registry"],
            )

    def test_no_change_when_same(self, edit_workspace):
        result = project_file_edit(
            "edit-project",
            "src/main.py",
            "def main():",
            "def main():",
            registry=edit_workspace["registry"],
        )
        assert result["replaced"] is False
        assert result["diff"] == ""

    def test_diff_contains_change(self, edit_workspace):
        result = project_file_edit(
            "edit-project",
            "src/main.py",
            "pass",
            "return 0",
            registry=edit_workspace["registry"],
        )
        assert result["replaced"] is True
        assert "-    pass" in result["diff"]
        assert "+    return 0" in result["diff"]

    def test_file_not_found(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError, match="not found"):
            project_file_edit(
                "edit-project",
                "nonexistent.py",
                "old",
                "new",
                registry=edit_workspace["registry"],
            )

    def test_hidden_path_rejected(self, edit_workspace):
        with pytest.raises(WorkspacePolicyError):
            project_file_edit(
                "edit-project",
                ".env",
                "SECRET=abc",
                "SECRET=xyz",
                registry=edit_workspace["registry"],
            )

    def test_content_exceeds_max_bytes(self, edit_workspace):
        # Create a file just under the limit
        project = edit_workspace["project"]
        (project / "near_limit.txt").write_text("a" * 999_990)
        with pytest.raises(WorkspacePolicyError, match="exceeds maximum"):
            project_file_edit(
                "edit-project",
                "near_limit.txt",
                "a" * 999_990,
                "b" * 1_000_010,  # replacement makes it too large
                max_bytes=1_000_000,
                registry=edit_workspace["registry"],
            )


# ── project_apply_patch tests ────────────────────────────────────


class TestApplyPatch:
    def test_clean_apply(self, edit_workspace):
        patch = """\
--- a/src/main.py
+++ b/src/main.py
@@ -1,2 +1,2 @@
-def main():
-    pass
+def entry():
+    return 0
"""
        result = project_apply_patch(
            "edit-project",
            "src/main.py",
            patch,
            registry=edit_workspace["registry"],
        )
        assert result["applied"] is True
        assert result["backup_hash"].startswith("sha256:")
        assert result["post_write"]["path"] == "src/main.py"
        assert result["post_write"]["file_exists"] is True
        assert result["post_write"]["current_hash"] == result["post_write"]["expected_hash"]
        assert result["post_write"]["verified"] is True
        content = (edit_workspace["project"] / "src" / "main.py").read_text()
        assert "def entry():" in content
        assert "return 0" in content
        # Response must not leak the patch text
        assert "patch" not in result or result["patch"] is None

    def test_hunk_conflict(self, edit_workspace):
        patch = """\
--- a/src/main.py
+++ b/src/main.py
@@ -1,2 +1,2 @@
-def nonexistent():
-    pass
+def entry():
+    return 0
"""
        with pytest.raises(PatchError, match="mismatch"):
            project_apply_patch(
                "edit-project",
                "src/main.py",
                patch,
                registry=edit_workspace["registry"],
            )

    def test_empty_patch(self, edit_workspace):
        with pytest.raises(PatchError, match="No hunks"):
            project_apply_patch(
                "edit-project",
                "src/main.py",
                "",
                registry=edit_workspace["registry"],
            )

    def test_file_not_found(self, edit_workspace):
        patch = """\
--- a/nonexistent.py
+++ b/nonexistent.py
@@ -1 +1 @@
-old
+new
"""
        with pytest.raises(WorkspacePolicyError, match="not found"):
            project_apply_patch(
                "edit-project",
                "nonexistent.py",
                patch,
                registry=edit_workspace["registry"],
            )

    def test_hidden_path_rejected(self, edit_workspace):
        patch = """\
--- a/.env
+++ b/.env
@@ -1 +1 @@
-SECRET=abc
+SECRET=xyz
"""
        with pytest.raises(WorkspacePolicyError):
            project_apply_patch(
                "edit-project",
                ".env",
                patch,
                registry=edit_workspace["registry"],
            )

    def test_backup_hash_matches(self, edit_workspace):
        original_content = (edit_workspace["project"] / "src" / "utils.py").read_text()
        import hashlib
        expected_hash = "sha256:" + hashlib.sha256(original_content.encode("utf-8")).hexdigest()

        patch = """\
--- a/src/utils.py
+++ b/src/utils.py
@@ -1,3 +1,3 @@
 # utils
 
-def helper():
-    return 42
+def compute():
+    return 0
"""
        result = project_apply_patch(
            "edit-project",
            "src/utils.py",
            patch,
            registry=edit_workspace["registry"],
        )
        assert result["backup_hash"] == expected_hash

    def test_symlink_target_rejected(self, edit_workspace):
        project = edit_workspace["project"]
        link = project / "link.py"
        link.symlink_to(project / "src" / "main.py")
        patch = """\
--- a/link.py
+++ b/link.py
@@ -1,2 +1,2 @@
-def main():
-    pass
+def entry():
+    return 0
"""
        with pytest.raises(SymlinkEscapeError):
            project_apply_patch(
                "edit-project",
                "link.py",
                patch,
                registry=edit_workspace["registry"],
            )

    @pytest.mark.parametrize("new_content", [
        "inserted\none\ntwo\nthree\n",
        "one\ninserted\ntwo\nthree\n",
        "one\ntwo\nthree\ninserted\n",
        "first\none\ntwo\nlast\nthree\n",
        "ONE\ntwo\nthree\ninserted\n",
    ])
    def test_zero_context_insertions_match_generated_diff(self, edit_workspace, new_content):
        from difflib import unified_diff

        from app.workspace.preview import project_file_preview_patch

        original = "one\ntwo\nthree\n"
        target = edit_workspace["project"] / "src" / "main.py"
        target.write_bytes(original.encode())
        patch = "".join(unified_diff(
            original.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile="a/src/main.py", tofile="b/src/main.py", n=0,
        ))
        registry = edit_workspace["registry"]
        preview = project_file_preview_patch("edit-project", "src/main.py", patch, registry=registry)
        assert target.read_bytes() == original.encode()
        applied = project_apply_patch("edit-project", "src/main.py", patch, registry=registry)
        assert target.read_bytes() == new_content.encode()
        assert preview["after_hash"] == applied["post_write"]["current_hash"]

    @pytest.mark.parametrize("header,body", [
        ("@@ -4,0 +5,1 @@", "+inserted\n"),
        ("@@ -1,1 +2,1 @@", "+inserted\n"),
        ("@@ -1,0 +2,1 @@", "-one\n+inserted\n"),
    ])
    def test_invalid_zero_context_insertion_does_not_mutate(self, edit_workspace, header, body):
        from app.workspace.preview import project_file_preview_patch

        target = edit_workspace["project"] / "src" / "main.py"
        original = b"one\ntwo\nthree\n"
        target.write_bytes(original)
        patch = "--- a/src/main.py\n+++ b/src/main.py\n" + header + "\n" + body
        for operation in (project_file_preview_patch, project_apply_patch):
            with pytest.raises(PatchError):
                operation("edit-project", "src/main.py", patch, registry=edit_workspace["registry"])
            assert target.read_bytes() == original

    def test_insertion_hunk_out_of_range_rejected(self, edit_workspace):
        """Regression: _apply_hunks() only bounds-checked old_start against
        result's length INSIDE the per-context-line loop -- a zero-context,
        pure-insertion hunk (only "+" lines, no "-"/context lines at all,
        which -U0-style diffs and hand-built agent patches can both
        produce) has old_lines_hunk == [], so that loop never runs and
        old_start was never validated at all. A hunk claiming to insert at
        line 1000 of a 3-line file silently landed at the END of the file
        instead of raising -- the caller got applied=True with no
        indication the line number was garbage.
        """
        patch = """\
--- a/src/main.py
+++ b/src/main.py
@@ -1000,0 +1001,1 @@
+INJECTED
"""
        with pytest.raises(PatchError, match="out of range"):
            project_apply_patch(
                "edit-project",
                "src/main.py",
                patch,
                registry=edit_workspace["registry"],
            )
        content = (edit_workspace["project"] / "src" / "main.py").read_text()
        assert "INJECTED" not in content

    def test_dev_null_deletes_file(self, edit_workspace):
        """Regression: a unified diff whose target is `/dev/null` (the git
        convention for "file deleted") must DELETE the file, not write it as
        a 1-byte newline. Before the fix, _apply_hunks() left the file
        present with content "\n" (trailing-newline preservation on an
        empty result).
        """
        patch = """\
--- a/README.md
+++ /dev/null
@@ -1 +0,0 @@
-# Edit Project
"""
        result = project_apply_patch(
            "edit-project",
            "README.md",
            patch,
            registry=edit_workspace["registry"],
        )
        assert result["applied"] is True
        assert not (edit_workspace["project"] / "README.md").exists()

    def test_dev_null_missing_file_rejected(self, edit_workspace):
        """Deleting a file that does not exist must raise, not silently
        succeed.
        """
        patch = """\
--- a/ghost.py
+++ /dev/null
@@ -1 +0,0 @@
-anything
"""
        with pytest.raises(WorkspacePolicyError, match="not found"):
            project_apply_patch(
                "edit-project",
                "ghost.py",
                patch,
                registry=edit_workspace["registry"],
            )

    def test_dev_null_substring_not_treated_as_deletion(self, edit_workspace):
        """Regression: only an exact `+++ /dev/null` target means deletion.

        A rename to a path that merely contains the substring "/dev/null"
        (e.g. `+++ b/docs/dev/null-guide.md`) must NOT delete the file.
        The old detector used `"/dev/null" in line`, which matched
        "docs/dev/null-guide.md" and wiped the file.
        """
        patch = """\
--- a/README.md
+++ b/docs/dev/null-guide.md
@@ -1 +1 @@
-# Edit Project
+# Renamed
"""
        result = project_apply_patch(
            "edit-project",
            "README.md",
            patch,
            registry=edit_workspace["registry"],
        )
        assert result["applied"] is True
        assert result.get("deleted") is not True
        target = edit_workspace["project"] / "README.md"
        assert target.exists()
        assert target.read_text().rstrip("\n") == "# Renamed"

    def test_crlf_file_keeps_crlf_line_endings(self, edit_workspace):
        """Regression: applying a patch to a CRLF file silently rewrote the
        WHOLE file to LF — splitlines() stripped the trailing \r and the
        join always used \n, so every unchanged line lost its \r. A patch
        touching one hunk must not normalize line endings of lines it never
        touched.
        """
        project = edit_workspace["project"]
        crlf_file = project / "src" / "crlf.py"
        original = "def first():\r\n    pass\r\n\r\ndef second():\r\n    pass\r\n"
        crlf_file.write_bytes(original.encode("utf-8"))

        patch = """\
--- a/src/crlf.py
+++ b/src/crlf.py
@@ -1,4 +1,4 @@
 def first():
     pass
 
-def second():
-    pass
+def second():
+    return 0
"""
        result = project_apply_patch(
            "edit-project",
            "src/crlf.py",
            patch,
            registry=edit_workspace["registry"],
        )
        assert result["applied"] is True
        content = crlf_file.read_bytes().decode("utf-8")
        assert "\r\n" in content
        assert content == (
            "def first():\r\n"
            "    pass\r\n"
            "\r\n"
            "def second():\r\n"
            "    return 0\r\n"
        )
        assert "\n" not in content.replace("\r\n", "")


@pytest.mark.parametrize(
    ("path", "bad_patch"),
    [
        ("README.md", "+++ /dev/null"),
        ("README.md", "--- a/README.md\n+++ /dev/null\n@@ -1 +0,0 @@\n-wrong-content\n"),
        ("src/main.py", "--- a/src/main.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-def main():\n"),
        ("README.md", "--- a/README.md\n+++ /dev/null\n@@ -1 +0,0 @@\n-# Edit Project\n+other\n"),
        ("README.md", "--- a/README.md\n+++ /dev/null\n@@ -50 +0,0 @@\n-# Edit Project\n"),
    ],
)
def test_dev_null_patch_must_attest_exact_full_file_before_deletion(
    edit_workspace, path: str, bad_patch: str
) -> None:
    target = edit_workspace["project"] / path
    before = target.read_bytes()

    with pytest.raises(PatchError):
        project_apply_patch(
            "edit-project", path, bad_patch, registry=edit_workspace["registry"]
        )

    assert target.exists()
    assert target.read_bytes() == before
