"""Frame-level continuity checks on generated PCM, independent of model weights."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def tone(amps, hz=200):
    env = np.repeat(np.asarray(amps, np.float32), 480)
    return (env * np.sin(2*np.pi*hz*np.arange(len(env))/48000)).astype(np.float32)


class SpeechSupportTests(unittest.TestCase):
    def support(self):
        from voice_studio.voice_quality import StreamingSpeechSupport
        return StreamingSpeechSupport()

    def test_lost_ending_is_supported_without_turning_up_normal_vowels(self):
        s = self.support()
        original = tone([.08]*16 + [.04]*4 + [.015]*4, 100)
        converted = tone([.12]*16 + [.012]*4 + [.005]*4)
        out = s.process(original, converted)
        np.testing.assert_array_equal(out[:16*480], converted[:16*480])
        self.assertGreater(np.linalg.norm(out[-1440:]), np.linalg.norm(converted[-1440:])*1.45)
        self.assertLessEqual(np.max(abs(out)-abs(converted)*2), 1.e-6)
        self.assertEqual(out.dtype, np.float32)

    def test_no_bleed_to_silence_or_unrelated_noise(self):
        s = self.support()
        source = tone([.08]*24)
        converted = tone([.08]*16 + [.006]*8)
        s.process(source, converted)
        quiet = np.full_like(source, .0002)
        for original, processed in ((source, quiet), (quiet, converted), (source, 0*converted)):
            np.testing.assert_array_equal(s.process(original, processed), processed)

    def test_preserve_normal_syllables_and_near_noise_below_the_voice_floor(self):
        # The reference may be louder than the target model. A syllable at
        # ordinary listening level should never trigger a second compressor.
        for value in (.05, .0018):
            source = np.full(480*26, .10, np.float32)
            output = np.full_like(source, .20)
            output[480*18:] = value
            np.testing.assert_array_equal(self.support().process(source, output), output)

    def test_aligned_decay_and_low_steady_gain_are_not_treated_as_holes(self):
        src = tone([.08]*25 + [.03]*5 + [.009]*5)
        for factor in (.25, 1., 2.):
            converted = src * factor
            np.testing.assert_array_equal(self.support().process(src, converted), converted)

    def test_release_cannot_step_when_source_moves_across_the_support_floor(self):
        # A 10 ms eligibility decision must not gate an already-slewed gain
        # envelope, even when the reference ends on an inference boundary.
        s = self.support()
        s.process(np.full(480*10,.09,'float32'), np.full(480*10,.08,'float32'))
        y = np.full(480*8,.008,'float32')
        x = np.full_like(y,.04)
        x[480*4:] = .0014
        output = s.process(x,y)
        self.assertGreater(float(output[480*4-1]),.013)
        self.assertLess(float(np.max(np.abs(np.diff(output)))), .0001)
        self.assertLess(float(output[-1]),.009)

    def test_chunking_reset_peaks_and_nonfinite_handling(self):
        src = tone([.1]*30 + [.034]*16 + [.1]*14)
        converted = tone([.24]*30 + [.009]*16 + [.95]*14)
        out = self.support().process(src, converted)
        s = self.support()
        sliced = np.concatenate([s.process(a,b) for a,b in zip(np.split(src, 6), np.split(converted, 6))])
        np.testing.assert_allclose(sliced, out, atol=1.e-7)
        self.assertLessEqual(float(np.max(abs(out))), .951)
        s.reset()
        np.testing.assert_array_equal(s.process(src, converted), out)
        for invalid in (src[1:], src * np.nan, src[:480]):
            with self.assertRaises(ValueError):
                s.process(invalid, converted)

    def test_uncorrelated_overlap_gets_power_support_but_matches_stay_unity(self):
        from voice_studio.voice_quality import blend_speech_overlap
        prev = tone([.07]*4, 200)
        other = tone([.07]*4, 400)
        ramp = np.sin(.5*np.pi*np.linspace(0, 1, len(prev), dtype=np.float32))**2
        mixed = blend_speech_overlap(prev, other, ramp, 0.)
        mid = slice(720, 1200)
        cross = prev*(1-ramp)+other*ramp
        self.assertGreater(np.linalg.norm(mixed[mid]), np.linalg.norm(cross[mid])*1.21)
        self.assertAlmostEqual(float(mixed[-1]), float(other[-1]), places=6)
        np.testing.assert_allclose(blend_speech_overlap(prev, prev, ramp, 1.), prev, atol=1e-7)
        np.testing.assert_allclose(blend_speech_overlap(np.zeros_like(prev), other, ramp, 0.), other*ramp, atol=1e-7)
        self.assertTrue(np.all(np.isfinite(mixed)))
