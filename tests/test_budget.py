import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.budget import (
    budget_profile_from_dict,
    budget_profile_to_dict,
    get_budget_profile,
    list_budget_profiles,
)


EXPECTED_PROFILES = {
    "research_only",
    "analysis",
    "documentation_read",
    "documentation_write",
    "data_intake",
    "tiny_fix",
    "small_patch",
    "medium_refactor",
    "feature_work",
    "architecture_review",
    "debug_failure",
    "test_work",
    "exploratory_work",
    "general_work",
    "maintenance_work",
    "supervised_work",
}


class BudgetTests(unittest.TestCase):
    def test_list_profiles_contains_expanded_set(self) -> None:
        names = set(list_budget_profiles())
        self.assertEqual(names, EXPECTED_PROFILES)

    def test_get_known_profile_fields(self) -> None:
        profile = get_budget_profile("small_patch")
        self.assertGreater(profile.max_tool_calls, 0)
        self.assertGreaterEqual(profile.max_thrift_calls, 0)
        self.assertGreaterEqual(profile.max_est_tokens, 0)
        self.assertIsInstance(profile.allow_edit, bool)
        self.assertIsInstance(profile.warn_threshold_pct, int)
        self.assertIsInstance(profile.ask_user_threshold_pct, int)

    def test_unknown_profile_raises(self) -> None:
        with self.assertRaises(ValueError):
            get_budget_profile("unknown")

    def test_serialize_roundtrip(self) -> None:
        profile = get_budget_profile("feature_work")
        payload = budget_profile_to_dict(profile)
        restored = budget_profile_from_dict(payload)
        self.assertEqual(profile, restored)

    def test_profile_dict_without_max_run_minutes_still_deserializes(self) -> None:
        payload = budget_profile_to_dict(get_budget_profile("feature_work"))
        payload.pop("max_run_minutes", None)
        restored = budget_profile_from_dict(payload)
        self.assertEqual(restored.max_run_minutes, 0)

    def test_maintenance_work_core_flags(self) -> None:
        profile = get_budget_profile("maintenance_work")
        self.assertTrue(profile.allow_execute)
        self.assertTrue(profile.allow_edit)
        self.assertTrue(profile.require_patch_check)
        self.assertFalse(profile.require_tests)
        self.assertFalse(profile.require_memory_write)

    def test_maintenance_work_limits_relative_to_other_profiles(self) -> None:
        maintenance = get_budget_profile("maintenance_work")
        research = get_budget_profile("research_only")
        feature = get_budget_profile("feature_work")
        supervised = get_budget_profile("supervised_work")

        self.assertGreater(maintenance.max_tool_calls, research.max_tool_calls)
        self.assertGreater(maintenance.max_files_read, research.max_files_read)
        self.assertGreater(maintenance.max_thrift_calls, research.max_thrift_calls)
        self.assertLess(maintenance.max_files_changed, feature.max_files_changed)
        self.assertLessEqual(maintenance.max_files_changed, supervised.max_files_changed)
        self.assertLess(maintenance.max_lines_added, feature.max_lines_added)
        self.assertLess(maintenance.max_lines_deleted, feature.max_lines_deleted)


if __name__ == "__main__":
    unittest.main()
