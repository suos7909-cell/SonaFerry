"""Near-digital-silence protection, not a speech/VAD or naturalness test."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio.xvc_silence import XvcSilenceGuard


class XvcSilenceTests(unittest.TestCase):
    def setUp(self):
        self.guard = XvcSilenceGuard()
        self.output = np.full(1920, .2, np.float32)

    def source(self, peak=0.):
        return np.full(3840, peak, np.float32)

    def test_startup_near_digital_silence_does_not_emit_a_model_hallucination(self):
        for peak in [0, 4e-6, 9e-5]:
            self.guard.reset()
            result = self.guard.process(self.source(peak), self.output)
            np.testing.assert_array_equal(result, 0)
            self.assertEqual(result.dtype, np.float32)
        self.assertGreaterEqual(self.guard.snapshot()['suppressed_samples'], 3*1920)

    def test_real_activity_fades_in_for_20ms_then_preserves_pcm_exactly(self):
        result = self.guard.process(self.source(.01), self.output)
        self.assertGreaterEqual(float(result[0]), 0)
        self.assertLess(float(result[0]), .001)
        self.assertTrue(np.all(np.diff(result[:320]) >= 0))
        np.testing.assert_array_equal(result[320:], self.output[320:])
        self.assertEqual(self.guard.snapshot()['fade_in_samples'], 320)

    def test_ordinary_and_quiet_voice_are_not_cut_by_a_vad(self):
        for peak in [.1, .001, .0002, np.float32(1e-4)]:
            self.guard.reset()
            self.guard.process(self.source(peak), self.output)
            waveform = np.linspace(-.3, .2, 1920, dtype=np.float32)
            np.testing.assert_array_equal(self.guard.process(self.source(peak), waveform), waveform)

    def test_actual_future_activity_protects_the_onset(self):
        current_and_future = self.source(0)
        current_and_future[-1] = .01
        result = self.guard.process(current_and_future, self.output)
        np.testing.assert_array_equal(result[320:], self.output[320:])
        self.assertEqual(self.guard.snapshot()['active_hops'], 1)

    def test_pause_tail_is_held_120ms_before_20ms_fade_to_zero(self):
        self.guard.process(self.source(.01), self.output)
        held = self.guard.process(self.source(0), self.output)
        np.testing.assert_array_equal(held, self.output)
        faded = self.guard.process(self.source(0), self.output)
        self.assertGreater(float(faded[0]), .19)
        self.assertTrue(np.all(np.diff(faded[:320]) <= 0))
        np.testing.assert_array_equal(faded[319:], 0)
        np.testing.assert_array_equal(self.guard.process(self.source(0), self.output), 0)
        stats = self.guard.snapshot()
        self.assertEqual(stats['held_samples'], 1920)
        self.assertEqual(stats['fade_out_samples'], 320)

    def test_overlapping_real_source_windows_preserve_hold_and_fade_boundary(self):
        # Unlike independent constant fixtures, these are consistent with a
        # real stream: successive 240-ms spans advance by exactly 120 ms.
        source = np.zeros(7680, np.float32)
        source[100] = .01
        spans = [source[start:start+3840] for start in [0, 1920, 3840]]
        np.testing.assert_array_equal(spans[0][1920:], spans[1][:1920])
        np.testing.assert_array_equal(spans[1][1920:], spans[2][:1920])
        self.guard.process(spans[0], self.output)
        np.testing.assert_array_equal(self.guard.process(spans[1], self.output), self.output)
        faded = self.guard.process(spans[2], self.output)
        self.assertGreater(faded[0], .19)
        np.testing.assert_array_equal(faded[319:], 0)

    def test_resume_uses_a_new_fade_in_without_gain_above_one(self):
        self.guard.process(self.source(.01), self.output)
        self.guard.process(self.source(0), self.output)
        self.guard.process(self.source(0), self.output)
        restored = self.guard.process(self.source(.001), self.output)
        self.assertTrue(np.isfinite(restored).all())
        self.assertTrue(np.all(restored >= 0))
        self.assertTrue(np.all(restored <= self.output))
        np.testing.assert_array_equal(restored[320:], self.output[320:])

    def test_reset_removes_prior_hold_and_envelope(self):
        self.guard.process(self.source(.1), self.output)
        self.guard.reset()
        np.testing.assert_array_equal(self.guard.process(self.source(0), self.output), 0)
        self.assertEqual(self.guard.snapshot()['gain'], 0)
        self.assertEqual(self.guard.snapshot()['hold_remaining_samples'], 0)

    def test_full_history_window_is_rejected_instead_of_driving_the_gate(self):
        with self.assertRaises(ValueError):
            self.guard.process(np.ones(38400, np.float32), self.output)

    def test_bad_shape_dtype_or_nonfinite_pcm_never_emits_audio(self):
        invalid = [np.ones(1920, np.float32), np.ones((3840, 1), np.float32),
                   np.ones(3840, np.float64), np.full(3840, np.nan, np.float32)]
        for source in invalid:
            with self.subTest(source=source.shape), self.assertRaises(ValueError):
                self.guard.process(source, self.output)
        self.guard.process(self.source(.1), self.output)
        for output in [np.full(1920, np.inf, np.float32), np.ones(1920, np.float64)]:
            with self.assertRaises(ValueError):
                self.guard.process(self.source(0), output)
        self.assertEqual(self.guard.snapshot()['gain'], 0)


if __name__ == '__main__':
    unittest.main()
