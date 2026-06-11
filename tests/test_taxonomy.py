import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.taxonomy import (
    looks_like_execute,
    looks_like_file_read,
    looks_like_path,
    namespace_and_action,
)


class TaxonomyTests(unittest.TestCase):
    def test_namespace_prefixes_and_dotted_names(self) -> None:
        self.assertEqual(namespace_and_action("thrift.file_window"), ("thrift", "file_window"))
        self.assertEqual(namespace_and_action("governor_patch_check"), ("governor", "patch_check"))

    def test_recent_runs_is_not_execute(self) -> None:
        namespace, action = namespace_and_action("governor.recent_runs")
        self.assertFalse(looks_like_execute(action, namespace))

    def test_governor_namespace_never_execute(self) -> None:
        self.assertFalse(looks_like_execute("run_tests", "governor"))

    def test_run_tests_action_is_execute(self) -> None:
        namespace, action = namespace_and_action("thrift.run_tests")
        self.assertTrue(looks_like_execute(action, namespace))

    def test_looks_like_path_requires_separator_or_extension(self) -> None:
        self.assertFalse(looks_like_path("fix v1.2"))
        self.assertFalse(looks_like_path("v1.2"))
        self.assertTrue(looks_like_path("src/auth.py"))
        self.assertTrue(looks_like_path("README.md"))
        self.assertTrue(looks_like_file_read("list"))


if __name__ == "__main__":
    unittest.main()
