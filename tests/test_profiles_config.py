import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_governor.service import doctor_data, list_profiles_data, start_run_data


class ProfilesConfigTests(unittest.TestCase):
    def test_custom_profile_loads_and_is_usable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "state" / "governor" / "profiles.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"profiles": {"my_profile": {"base": "small_patch", "max_tool_calls": 3}}}), encoding="utf-8")
            payload = list_profiles_data(root)
            self.assertIn("my_profile", payload["profiles"])
            started = start_run_data(root, "task", "my_profile")
            self.assertEqual(started["run"]["profile"], "my_profile")

    def test_bad_profile_type_lands_in_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "state" / "governor" / "profiles.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"profiles": {"broken": {"base": "small_patch", "max_tool_calls": "abc"}}}), encoding="utf-8")
            payload = list_profiles_data(root)
            self.assertIn("broken", payload["profile_errors"])
            self.assertIn("small_patch", payload["profiles"])

    def test_profiles_cache_invalidates_on_mtime_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "state" / "governor" / "profiles.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"profiles": {"first_profile": {"base": "small_patch"}}}), encoding="utf-8")
            first = list_profiles_data(root)
            self.assertIn("first_profile", first["profiles"])

            original_mtime = config.stat().st_mtime
            config.write_text(json.dumps({"profiles": {"second_profile": {"base": "small_patch"}}}), encoding="utf-8")
            os.utime(config, (original_mtime + 5.0, original_mtime + 5.0))

            second = list_profiles_data(root)
            self.assertNotIn("first_profile", second["profiles"])
            self.assertIn("second_profile", second["profiles"])

    def test_doctor_reflects_config_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "state" / "governor" / "profiles.json"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(json.dumps({"profiles": {"my_profile": {"base": "small_patch"}}}), encoding="utf-8")
            payload = doctor_data(root, "0.0.test")
            self.assertTrue(payload["profiles_config_exists"])
            self.assertEqual(payload["custom_profile_count"], 1)


if __name__ == "__main__":
    unittest.main()
