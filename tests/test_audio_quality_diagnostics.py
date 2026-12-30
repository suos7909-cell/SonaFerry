"""Objective artifact checks do not substitute for a listening review."""
import importlib.util
from pathlib import Path
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]


class AudioQualityDiagnosticsTests(unittest.TestCase):
    def module(self):
        path = ROOT / "scripts/diagnose_voice_quality.py"
        self.assertTrue(path.is_file(), "Artifact measurements must be reproducible")
        spec = importlib.util.spec_from_file_location("diagnose_voice_quality", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_detects_injected_periodic_block_discontinuities(self):
        module = self.module()
        rate = 48000
        samples = .15 * np.sin(2 * np.pi * 1000 * np.arange(rate * 3) / rate)
        smooth = module.analyze_samples(samples, rate)
        shifted = samples.copy()
        for start in range(round(rate * .4), len(samples), round(rate * .8)):
            shifted[start:start + round(rate * .4)] += .6
        broken = module.analyze_samples(shifted, rate)
        self.assertLess(smooth["boundary_jump_to_control_p95"], 2)
        self.assertGreater(broken["boundary_jump_to_control_p95"], 10)

    def test_reports_clipping_without_calling_it_naturalness(self):
        module = self.module()
        result = module.analyze_samples(np.tile([1., -1.], 1000), 48000)
        self.assertEqual(result["hard_clip_fraction"], 1)
        self.assertFalse(result["listening_review_completed"])
        self.assertNotIn("natural", result)

    def test_detects_opposed_stereo_downmix_cancellation(self):
        module = self.module()
        wave = .2 * np.sin(2 * np.pi * 220 * np.arange(48000) / 48000)
        result = module.analyze_samples(np.column_stack([wave, -wave]), 48000)
        self.assertGreater(result["stereo_downmix_loss_db"], 60)


if __name__ == "__main__":
    unittest.main()
