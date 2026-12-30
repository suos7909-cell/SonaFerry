"""Appearance migrations keep existing choices and give new users the dark studio."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from voice_studio.appearance import AppearanceStore


class AppearanceStoreTests(unittest.TestCase):
    def test_new_profile_opens_dark_without_creating_a_preferences_file(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AppearanceStore(Path(directory))
            self.assertEqual(store.mode, "dark")
            self.assertFalse(store.reduced_motion)
            self.assertFalse(store.reduced_transparency)
            self.assertFalse(store.path.exists())

    def test_saved_light_profile_keeps_its_accessibility_choices(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "appearance.json"
            path.write_text(json.dumps({"schema": 1, "mode": "light",
                "reduced_motion": True, "reduced_transparency": True}), encoding="utf-8")
            store = AppearanceStore(Path(directory))
            self.assertEqual(store.mode, "light")
            self.assertTrue(store.reduced_motion)
            self.assertTrue(store.reduced_transparency)

    def test_invalid_preference_file_uses_dark_and_does_not_overwrite_it(self):
        for content in ("{bad json", "[]", '{"schema": 2, "mode": "light"}', " " * 4097):
            with self.subTest(content=content[:40]), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "appearance.json"
                path.write_text(content, encoding="utf-8")
                store = AppearanceStore(Path(directory))
                self.assertEqual(store.mode, "dark")
                self.assertEqual(path.read_text(encoding="utf-8"), content)

    def test_saving_an_accessibility_change_retains_existing_light_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "appearance.json"
            path.write_text('{"schema": 1, "mode": "light"}', encoding="utf-8")
            store = AppearanceStore(Path(directory))
            store.save(reduced_motion=True)
            restored = AppearanceStore(Path(directory))
            self.assertEqual(restored.mode, "light")
            self.assertTrue(restored.reduced_motion)
            self.assertFalse(restored.reduced_transparency)

    def test_failed_save_leaves_the_loaded_preference_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            store = AppearanceStore(Path(directory))
            store.save(mode="light", reduced_motion=True)
            store.path = Path(directory) / "not-a-directory" / "appearance.json"
            store.path.parent.write_text("occupied", encoding="utf-8")
            with self.assertRaises(OSError):
                store.save(mode="dark", reduced_motion=False)
            self.assertEqual(store.mode, "light")
            self.assertTrue(store.reduced_motion)


if __name__ == "__main__":
    unittest.main()
