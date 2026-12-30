"""Generated audio must never silently become an approved product audition."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class PreviewReviewTests(unittest.TestCase):
    def module(self):
        spec = importlib.util.spec_from_file_location("generate_voice_previews", ROOT / "scripts/generate_voice_previews.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_attach_is_rejected_before_audio_dependencies_or_reference_creation(self):
        module = self.module()
        prior_path = sys.path[:]
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"numpy": None}), patch.dict(os.environ):
            root = Path(directory)
            failure = None
            try:
                module.generate(root, root / "reference.wav", 1, True, synthetic_reference=True)
            except Exception as error:
                failure = error
            finally:
                sys.path[:] = prior_path
            self.assertIsInstance(failure, ValueError, "Review refusal must precede heavy dependency imports")
            self.assertIn("听辨", str(failure))
            self.assertEqual(list(root.iterdir()), [], "Refusal must not create even a synthetic reference")

    def test_review_rendering_remains_a_separate_opt_in_from_product_attachment(self):
        module = self.module()
        prior_path = sys.path[:]
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {"numpy": None}), patch.dict(os.environ):
            root = Path(directory)
            try:
                with self.assertRaises(ModuleNotFoundError):
                    module.generate(root, root / "reference.wav", 1, False)
            finally:
                sys.path[:] = prior_path


if __name__ == "__main__":
    unittest.main()
