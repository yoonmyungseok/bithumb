import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from runtime_config import ConfigPresetStore


class ConfigPresetStoreTests(unittest.TestCase):
    """전략 프리셋 및 공통 설정 변경 이력 저장소 단위 테스트"""

    def test_builtin_and_custom_presets_filter_unknown_keys(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = ConfigPresetStore(exchange="upbit", data_dir=tmpdir)
            builtins = store.list_presets()
            builtin_ids = {p["id"] for p in builtins}
            self.assertTrue({"defensive", "balanced", "trend"}.issubset(builtin_ids))

            saved = store.save_custom_preset(
                name="업비트 단타 테스트",
                settings={
                    "TRAILING_START_PCT": 0.04,
                    "UPBIT_SECRET_KEY": "MUST_NOT_BE_SAVED",
                },
            )
            self.assertIn("TRAILING_START_PCT", saved["settings"])
            self.assertNotIn("UPBIT_SECRET_KEY", saved["settings"])

            loaded = store.get_preset(saved["id"])
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["settings"]["TRAILING_START_PCT"], 0.04)

    def test_record_change_records_only_diff_and_ignores_identical(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            store = ConfigPresetStore(exchange="upbit", data_dir=tmpdir)
            no_diff = store.record_change(
                before_settings={"TRAILING_START_PCT": 0.035},
                after_settings={"TRAILING_START_PCT": 0.035},
            )
            self.assertIsNone(no_diff)

            ev = store.record_change(
                before_settings={"TRAILING_START_PCT": 0.035, "MAX_ALT_ALLOC_PCT": 0.15},
                after_settings={"TRAILING_START_PCT": 0.045, "MAX_ALT_ALLOC_PCT": 0.15, "UPBIT_ACCESS_KEY": "SECRET"},
                source="preset",
                label="추세추종형",
            )
            self.assertIsNotNone(ev)
            self.assertEqual(len(ev["changes"]), 1)
            self.assertEqual(ev["changes"][0]["key"], "TRAILING_START_PCT")
            self.assertEqual(ev["changes"][0]["before"], 0.035)
            self.assertEqual(ev["changes"][0]["after"], 0.045)

            history = store.get_history(limit=10)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["label"], "추세추종형")


if __name__ == "__main__":
    unittest.main()
