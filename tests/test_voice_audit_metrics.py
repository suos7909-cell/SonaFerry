"""Detect specific acoustic regressions without claiming human naturalness."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from diagnose_voice_quality import analyze_aligned_envelopes


class VoiceAuditMetricTests(unittest.TestCase):
    def reference(self):
        rate = 48000
        t = np.arange(rate) / rate
        source = (.1 * np.sin(2 * np.pi * 170 * t)).astype(np.float32)
        source[:rate // 3] = 0
        source[2 * rate // 3:] = 0
        return source, rate

    def test_detects_generated_energy_during_quiet_source(self):
        source, rate = self.reference()
        clean = analyze_aligned_envelopes(source, source, rate)
        leaked = analyze_aligned_envelopes(source, source + .02, rate)
        self.assertLess(clean['output_rms_on_quiet_reference_dbfs'], -100)
        self.assertGreater(leaked['output_rms_on_quiet_reference_dbfs'], -35)
        self.assertFalse(leaked['listening_review_completed'])

    def test_dropped_active_speech_is_not_a_successful_silence_cleanup(self):
        source, rate = self.reference()
        result = analyze_aligned_envelopes(source, np.zeros_like(source), rate)
        self.assertGreater(result['active_reference_frames'], 0)
        self.assertEqual(result['output_silent_fraction_on_active_reference'], 1)

    def test_known_output_guard_delay_is_removed_before_comparison(self):
        source, rate = self.reference()
        delayed = np.pad(source, (240, 0))[:len(source)]
        result = analyze_aligned_envelopes(source, delayed, rate, output_delay_samples=240)
        self.assertAlmostEqual(result['active_envelope_correlation'], 1)
        self.assertEqual(result['output_silent_fraction_on_active_reference'], 0)


if __name__ == '__main__':
    unittest.main()
