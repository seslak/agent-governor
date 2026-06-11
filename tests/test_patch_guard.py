import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.budget import get_budget_profile
from agent_governor.patch_guard import analyze_unified_diff, evaluate_patch, get_git_diff, get_untracked_files


class PatchGuardTests(unittest.TestCase):
    def test_empty_diff(self) -> None:
        stats = analyze_unified_diff("")
        self.assertEqual(stats.files_changed, 0)
        self.assertEqual(stats.total_lines_changed, 0)

    def test_one_file_diff(self) -> None:
        diff = """diff --git a/a.txt b/a.txt
index 111..222 100644
--- a/a.txt
+++ b/a.txt
@@ -1 +1,2 @@
-old
+new
+line2
"""
        stats = analyze_unified_diff(diff)
        self.assertEqual(stats.files_changed, 1)
        self.assertEqual(stats.lines_added, 2)
        self.assertEqual(stats.lines_deleted, 1)
        self.assertEqual(stats.total_lines_changed, 3)
        self.assertEqual(stats.largest_file, "a.txt")

    def test_multi_file_diff(self) -> None:
        diff = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-old
+new
diff --git a/b.txt b/b.txt
--- a/b.txt
+++ b/b.txt
@@ -1 +1,2 @@
-old
+new
+new2
"""
        stats = analyze_unified_diff(diff)
        self.assertEqual(stats.files_changed, 2)
        self.assertEqual(stats.total_lines_changed, 5)

    def test_metadata_lines_not_counted(self) -> None:
        diff = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -0,0 +1 @@
+hello
"""
        stats = analyze_unified_diff(diff)
        self.assertEqual(stats.lines_added, 1)
        self.assertEqual(stats.lines_deleted, 0)

    def test_diff_lines_starting_with_double_prefix_are_counted(self) -> None:
        diff = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
---foo
+++bar
"""
        stats = analyze_unified_diff(diff)
        self.assertEqual(stats.lines_deleted, 1)
        self.assertEqual(stats.lines_added, 1)

    def test_diff_header_with_quoted_spaces_uses_target_path(self) -> None:
        diff = """diff --git "a/my file.py" "b/my file.py"
--- a/my file.py
+++ b/my file.py
@@ -1 +1 @@
-old
+new
"""
        stats = analyze_unified_diff(diff)
        self.assertEqual(stats.files, ["my file.py"])
        self.assertEqual(stats.largest_file, "my file.py")

    def test_over_budget_files_warning(self) -> None:
        profile = get_budget_profile("tiny_fix")
        diff = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-old
+new
diff --git a/b.txt b/b.txt
--- a/b.txt
+++ b/b.txt
@@ -1 +1 @@
-old
+new
diff --git a/c.txt b/c.txt
--- a/c.txt
+++ b/c.txt
@@ -1 +1 @@
-old
+new
"""
        stats = analyze_unified_diff(diff)
        result = evaluate_patch(stats, profile)
        self.assertTrue(result.warnings)

    def test_architecture_review_forbids_changes(self) -> None:
        profile = get_budget_profile("architecture_review")
        diff = """diff --git a/a.txt b/a.txt
--- a/a.txt
+++ b/a.txt
@@ -1 +1 @@
-old
+new
"""
        stats = analyze_unified_diff(diff)
        result = evaluate_patch(stats, profile)
        self.assertEqual(result.risk, "high")

    def test_get_git_diff_uses_safe_flags(self) -> None:
        with mock.patch("agent_governor.patch_guard.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = ""
            get_git_diff(Path("."))
        argv = run.call_args[0][0]
        self.assertIn("--no-ext-diff", argv)
        self.assertIn("--no-textconv", argv)

    def test_get_git_diff_prefers_head_for_staged_changes(self) -> None:
        head_result = mock.Mock(returncode=0, stdout="diff --git a/a.py b/a.py\n")
        with mock.patch("agent_governor.patch_guard.subprocess.run", side_effect=[head_result]) as run:
            diff = get_git_diff(Path("."))
        self.assertEqual(diff, "diff --git a/a.py b/a.py\n")
        self.assertEqual(run.call_args_list[0].args[0][6], "HEAD")

    def test_get_git_diff_falls_back_when_head_diff_fails(self) -> None:
        head_result = mock.Mock(returncode=1, stdout="")
        worktree_result = mock.Mock(returncode=0, stdout="fallback")
        with mock.patch("agent_governor.patch_guard.subprocess.run", side_effect=[head_result, worktree_result]) as run:
            diff = get_git_diff(Path("."))
        self.assertEqual(diff, "fallback")
        self.assertEqual(run.call_args_list[1].args[0][5], "diff")

    def test_get_untracked_files_returns_list(self) -> None:
        result = mock.Mock(returncode=0, stdout="new.py\nfolder/other.txt\n")
        with mock.patch("agent_governor.patch_guard.subprocess.run", return_value=result):
            files = get_untracked_files(Path("."))
        self.assertEqual(files, ["new.py", "folder/other.txt"])


if __name__ == "__main__":
    unittest.main()
