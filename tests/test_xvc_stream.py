"""Fixed-hop PCM accounting and stale-speech rejection, without a model/device."""
from pathlib import Path
import json
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio.xvc_stream import XvcStream


class XvcStreamTests(unittest.TestCase):
    def setUp(self):
        self.stream = XvcStream()

    def samples(self, start, count):
        return np.arange(start, start + count, dtype=np.float32)

    def ready(self):
        self.stream.push(self.samples(0, 3840), sample_position=0)
        return self.stream.next_window()

    def model_array(self, current=1., tail=2.):
        # Model-result test fixture, never a fallback inside the stream core.
        result = np.full(38400, -9., dtype=np.float32)
        result[34560:36480] = current
        result[36480:36800] = tail
        return result

    def test_waits_for_all_real_future_without_right_padding(self):
        self.stream.push(self.samples(1, 3839), sample_position=0)
        self.assertIsNone(self.stream.next_window())
        self.stream.push(self.samples(3840, 1), sample_position=3839)
        window = self.stream.next_window()
        self.assertEqual(window.samples.shape, (38400,))
        self.assertEqual(window.samples.dtype, np.float32)
        np.testing.assert_array_equal(window.samples[:34560], 0)
        np.testing.assert_array_equal(window.samples[34560:], self.samples(1, 3840))
        self.assertEqual(window.sample_position, 0)

    def test_arbitrary_capture_chunks_preserve_positions_and_owned_pcm(self):
        source = self.samples(0, 3840)
        for left, right in [(0, 319), (319, 1444), (1444, 3840)]:
            self.stream.push(source[left:right], sample_position=left)
        source.fill(-100)
        window = self.stream.next_window()
        np.testing.assert_array_equal(window.samples[34560:], self.samples(0, 3840))

    def test_each_next_window_advances_only_1920_real_samples(self):
        first = self.ready()
        self.stream.accept_output(first, self.model_array())
        self.assertIsNone(self.stream.next_window())
        self.stream.push(self.samples(3840, 1920), sample_position=3840)
        second = self.stream.next_window()
        self.assertEqual(second.sample_position, 1920)
        np.testing.assert_array_equal(second.samples[:32640], 0)
        np.testing.assert_array_equal(second.samples[32640:], self.samples(0, 5760))

    def test_history_is_exact_after_many_hops_without_cache_growth(self):
        self.stream.push(self.samples(0, 3840), sample_position=0)
        for step in range(24):
            if step:
                self.stream.push(self.samples(3840 + (step-1)*1920, 1920),
                                 sample_position=3840 + (step-1)*1920)
            window = self.stream.next_window()
            start = step*1920 - 34560
            if start >= 0:
                np.testing.assert_array_equal(window.samples, self.samples(start, 38400))
            self.stream.accept_output(window, self.model_array())
            self.assertLessEqual(self.stream.snapshot()['pending_samples'], 3840)
        self.assertEqual(self.stream.snapshot()['history_real_samples'], 34560)
        self.assertEqual(self.stream.snapshot()['emitted_samples'], 24*1920)

    def test_only_one_model_window_can_be_in_flight(self):
        first = self.ready()
        with self.assertRaises(RuntimeError):
            self.stream.next_window()
        self.stream.accept_output(first, self.model_array())
        with self.assertRaises(ValueError):
            self.stream.accept_output(first, self.model_array())

    def test_first_result_is_exact_current_crop_without_fade_from_zero(self):
        window = self.ready()
        result = self.model_array()
        result[34560:36480] = np.linspace(-1, 1, 1920, dtype=np.float32)
        output = self.stream.accept_output(window, result)
        self.assertEqual(output.shape, (1920,))
        self.assertEqual(output.dtype, np.float32)
        np.testing.assert_array_equal(output, result[34560:36480])

    def test_cosine_crossfade_uses_previous_smooth_tail_only(self):
        first = self.ready()
        result = self.model_array(current=1, tail=2)
        self.stream.accept_output(first, result)
        result.fill(99)  # The previous smooth tail must be owned by the core.
        self.stream.push(self.samples(3840, 1920), sample_position=3840)
        second = self.stream.next_window()
        output = self.stream.accept_output(second, self.model_array(current=6, tail=9))
        fade = .5*(1-np.cos(np.pi*np.linspace(0, 1, 320, dtype=np.float32)))
        np.testing.assert_allclose(output[:320], 2*(1-fade) + 6*fade, atol=1e-6)
        np.testing.assert_array_equal(output[320:], 6)
        self.assertEqual(float(output[0]), 2)
        self.assertEqual(float(output[319]), 6)

    def test_opposite_vowel_phase_does_not_cancel_the_word_mid_overlap(self):
        first = self.ready()
        wave = (.06*np.sin(np.arange(38400)*2*np.pi/80)).astype(np.float32)
        self.stream.accept_output(first, wave)
        self.stream.push(self.samples(3840,1920), sample_position=3840)
        out = self.stream.accept_output(self.stream.next_window(), -wave)
        self.assertGreater(float(np.std(out[112:208])),.034)
        state = self.stream.snapshot()
        self.assertLessEqual(abs(state['alignment_offset_samples']),64)
        self.assertEqual(state['emitted_samples'],3840)
        self.stream.reset()
        self.assertEqual(self.stream.snapshot()['alignment_offset_samples'],0)

    def test_silent_reference_does_not_pull_a_loud_adjacent_window_into_the_crop(self):
        first = self.ready()
        self.stream.accept_output(first, np.zeros(38400,'float32'))
        self.stream.push(self.samples(3840,1920), sample_position=3840)
        samples = self.model_array(current=0,tail=.7)
        out = self.stream.accept_output(self.stream.next_window(),samples)
        np.testing.assert_array_equal(out,np.zeros(1920))

    def test_alignment_weights_the_middle_where_cancellation_is_strongest(self):
        from voice_studio.speech_overlap import align_speech_hop
        tone = (.05*np.sin(np.arange(-64,384)*2*np.pi/80)).astype('float32')
        previous = tone[64:384].copy()
        previous[98:222] *= -1
        offset,score = align_speech_hop(previous,tone,64)
        self.assertGreater(abs(offset),24)
        self.assertGreater(score,.2)

    def test_input_gap_clears_history_and_tail_before_new_speech(self):
        first = self.ready()
        self.stream.accept_output(first, self.model_array(current=1, tail=2))
        changed = self.stream.push(self.samples(10000, 3840), sample_position=10000)
        self.assertTrue(changed)
        new = self.stream.next_window()
        np.testing.assert_array_equal(new.samples[:34560], 0)
        np.testing.assert_array_equal(new.samples[34560:], self.samples(10000, 3840))
        output = self.stream.accept_output(new, self.model_array(current=7))
        np.testing.assert_array_equal(output, 7)
        self.assertEqual(self.stream.snapshot()['last_discontinuity'], 'input_gap')

    def test_backlog_overflow_invalidates_inflight_and_keeps_only_fresh_input(self):
        old = self.ready()
        changed = self.stream.push(self.samples(3840, 3840), sample_position=3840)
        self.assertTrue(changed)
        with self.assertRaises(ValueError):
            self.stream.accept_output(old, self.model_array())
        fresh = self.stream.next_window()
        np.testing.assert_array_equal(fresh.samples[:34560], 0)
        np.testing.assert_array_equal(fresh.samples[34560:], self.samples(3840, 3840))
        self.assertEqual(fresh.sample_position, 3840)
        state = self.stream.snapshot()
        self.assertEqual(state['discontinuities'], 1)
        self.assertEqual(state['overflow_events'], 1)
        self.assertEqual(state['invalidated_windows'], 1)

    def test_oversized_push_retains_latest_real_samples_in_bounded_storage(self):
        self.assertTrue(self.stream.push(self.samples(0, 100000), sample_position=0))
        state = self.stream.snapshot()
        self.assertEqual(state['pending_samples'], 3840)
        self.assertEqual(state['dropped_input_samples'], 100000-3840)
        latest = self.stream.next_window()
        self.assertEqual(latest.sample_position, 100000-3840)
        np.testing.assert_array_equal(latest.samples[34560:], self.samples(100000-3840, 3840))

    def test_small_overflow_discards_all_older_pending_instead_of_splicing_it(self):
        self.stream.push(self.samples(0, 3840), sample_position=0)
        self.assertTrue(self.stream.push(self.samples(3840, 320), sample_position=3840))
        self.assertEqual(self.stream.snapshot()['pending_samples'], 320)
        self.assertIsNone(self.stream.next_window())
        self.stream.push(self.samples(4160, 3520), sample_position=4160)
        fresh = self.stream.next_window()
        self.assertEqual(fresh.sample_position, 3840)
        np.testing.assert_array_equal(fresh.samples[:34560], 0)
        np.testing.assert_array_equal(fresh.samples[34560:], self.samples(3840, 3840))

    def test_late_old_result_cannot_invalidate_an_already_issued_fresh_window(self):
        old = self.ready()
        self.stream.push(self.samples(3840, 3840), sample_position=3840)
        fresh = self.stream.next_window()
        before = self.stream.snapshot()
        with self.assertRaises(ValueError):
            self.stream.accept_output(old, self.model_array(current=99))
        self.assertEqual(self.stream.snapshot(), before)
        np.testing.assert_array_equal(self.stream.accept_output(fresh, self.model_array(current=7)), 7)

    def test_explicit_discontinuity_rejects_late_model_output(self):
        old = self.ready()
        self.stream.discontinuity('source_disconnected')
        with self.assertRaises(ValueError):
            self.stream.accept_output(old, self.model_array())
        self.assertIsNone(self.stream.next_window())
        self.assertEqual(self.stream.snapshot()['history_real_samples'], 0)
        self.assertEqual(self.stream.snapshot()['tail_samples'], 0)

    def test_reset_clears_unemitted_lookahead_and_reopens_after_stop(self):
        old = self.ready()
        self.stream.stop()
        self.assertIsNone(self.stream.next_window())
        with self.assertRaises(RuntimeError):
            self.stream.push(np.ones(3840, dtype=np.float32))
        with self.assertRaises(ValueError):
            self.stream.accept_output(old, self.model_array())
        self.stream.reset()
        self.assertFalse(self.stream.snapshot()['stopped'])
        self.assertEqual(self.stream.snapshot()['pending_samples'], 0)
        self.assertIsNone(self.stream.next_window())
        self.stream.push(np.ones(3839, dtype=np.float32))
        self.assertIsNone(self.stream.next_window())

    def test_stop_reset_rejects_old_result_even_at_identical_source_position(self):
        old = self.ready()
        self.stream.stop()
        self.stream.reset()
        fresh = self.ready()
        self.assertEqual(old.sample_position, fresh.sample_position)
        self.assertNotEqual(old.generation, fresh.generation)
        with self.assertRaises(ValueError):
            self.stream.accept_output(old, self.model_array(current=99))
        np.testing.assert_array_equal(self.stream.accept_output(fresh, self.model_array(current=7)), 7)

    def test_rejects_bad_input_without_consuming_valid_pending_samples(self):
        self.stream.push(np.ones(100, dtype=np.float32), sample_position=0)
        before = self.stream.snapshot()
        invalid = [np.ones(3, dtype=np.float64), np.ones((3, 1), dtype=np.float32),
                   np.array([np.nan], dtype=np.float32), np.array([np.inf], dtype=np.float32), [1., 2.]]
        for samples in invalid:
            with self.subTest(samples=repr(samples)):
                with self.assertRaises(ValueError):
                    self.stream.push(samples)
                self.assertEqual(self.stream.snapshot(), before)
        for position in [-1, True, 1.5]:
            with self.assertRaises(ValueError):
                self.stream.push(np.ones(1, dtype=np.float32), sample_position=position)

    def test_invalid_model_output_is_a_discontinuity_never_raw_audio_fallback(self):
        for result in [np.ones(1920, dtype=np.float32), np.ones((1, 1, 38400), dtype=np.float32),
                       np.ones(38400, dtype=np.float64), np.full(38400, np.nan, dtype=np.float32)]:
            self.stream.reset()
            window = self.ready()
            with self.assertRaises(ValueError):
                self.stream.accept_output(window, result)
            self.assertIsNone(self.stream.next_window())
            self.assertEqual(self.stream.snapshot()['tail_samples'], 0)
            self.assertEqual(self.stream.snapshot()['last_discontinuity'], 'invalid_model_output')

    def test_invalid_result_after_success_clears_existing_tail_and_history(self):
        first = self.ready()
        self.stream.accept_output(first, self.model_array(current=1, tail=9))
        self.stream.push(self.samples(3840, 1920), sample_position=3840)
        second = self.stream.next_window()
        with self.assertRaises(ValueError):
            self.stream.accept_output(second, np.full(38400, np.nan, dtype=np.float32))
        state = self.stream.snapshot()
        self.assertEqual(state['history_real_samples'], 0)
        self.assertEqual(state['pending_samples'], 0)
        self.assertEqual(state['tail_samples'], 0)
        self.assertFalse(state['inflight'])
        self.stream.push(self.samples(10000, 3840), sample_position=10000)
        fresh = self.stream.next_window()
        np.testing.assert_array_equal(fresh.samples[:34560], 0)
        np.testing.assert_array_equal(self.stream.accept_output(fresh, self.model_array(current=3)), 3)

    def test_configuration_and_telemetry_are_bounded_and_json_safe(self):
        for value in [0, 1, 17, True, 2.5]:
            with self.assertRaises(ValueError):
                XvcStream(max_pending_hops=value)
        stream = XvcStream(max_pending_hops=3)
        self.assertEqual(stream.snapshot()['max_pending_samples'], 5760)
        json.dumps(stream.snapshot())


if __name__ == '__main__':
    unittest.main()
