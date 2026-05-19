import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.budget import get_budget_profile
from agent_governor.patch_guard import analyze_unified_diff, evaluate_patch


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


if __name__ == "__main__":
    unittest.main()
