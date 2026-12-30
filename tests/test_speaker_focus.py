"""A target speaker must never silently fall back to unfiltered audio."""
from __future__ import annotations
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))


def features():
    from voice_studio.speaker_focus import SHAPES
    data = {k: np.full(s, .0125, np.float32) for k, s in SHAPES.items()}
    data['speaker'] = np.eye(1, 192, dtype=np.float32).ravel()
    data['phrase'] = data['speaker'].copy()
    return data


class ProfileTests(unittest.TestCase):
    def test_corrupt_or_missing_active_profile_cannot_run(self):
        from voice_studio.speaker_profile import SpeakerProfile
        with tempfile.TemporaryDirectory() as d:
            profile = SpeakerProfile(Path(d))
            self.assertFalse(profile.enabled())
            self.assertFalse(profile.present())
            with self.assertRaises(ValueError):
                profile.enable(True)
            profile.path.write_bytes(b'broken')
            with self.assertRaises(ValueError):
                profile.enabled()
            profile.delete()
            self.assertFalse(profile.present())

    def test_invalid_feature_tensor_is_rejected_before_protection(self):
        from voice_studio.speaker_focus import serialize
        v = features()
        v['k'][0,0,0,0] = np.nan
        with self.assertRaises(ValueError):
            serialize(v)
        v = features()
        v['v'] = v['v'].ravel()
        with self.assertRaises(ValueError):
            serialize(v)
        v = features()
        v['speaker'].fill(0)
        with self.assertRaises(ValueError):
            serialize(v)

    def test_fixed_binary_format_strict_length_and_detached_features(self):
        from voice_studio.speaker_focus import serialize, deserialize
        v = features()
        raw = serialize(v)
        for bad in (b'', raw[1:], raw + b'a', bytes(len(raw))):
            with self.assertRaises(ValueError):
                deserialize(bad)
        recovered = deserialize(raw)
        for k in v:
            np.testing.assert_array_equal(v[k], recovered[k])
            self.assertFalse(np.shares_memory(v[k], recovered[k]))

    @unittest.skipUnless(os.name == 'nt', 'Windows user protection')
    def test_real_encryption_replacement_disable_and_delete(self):
        from voice_studio.speaker_profile import SpeakerProfile
        with tempfile.TemporaryDirectory() as d:
            p = SpeakerProfile(Path(d))
            secret = b'enrollment-probe' * 400
            p.store(secret)
            self.assertTrue(p.enabled())
            self.assertNotIn(secret[:64], p.path.read_bytes())
            self.assertEqual(p.read_active(), secret)
            p.enable(False)
            self.assertFalse(p.enabled())
            with self.assertRaises(ValueError):
                p.read_active()
            p.enable(True)
            self.assertEqual(p.read_active(), secret)
            with patch('voice_studio.speaker_profile.os.replace', side_effect=OSError):
                with self.assertRaises(OSError):
                    p.store(b'replacement')
            self.assertEqual(p.read_active(), secret)
            self.assertEqual(len(list(Path(d).iterdir())), 1)
            blob = bytearray(p.path.read_bytes())
            blob[-1] ^= 1
            p.path.write_bytes(blob)
            with self.assertRaises(ValueError):
                p.read_active()
            p.delete()
            self.assertFalse(p.enabled())
            self.assertFalse(list(Path(d).iterdir()))

    def test_dependencies_not_loaded_or_downloaded_when_disabled(self):
        from voice_studio.speaker_focus import open_focus
        with patch('voice_studio.speaker_focus.load_models', side_effect=AssertionError):
            self.assertIsNone(open_focus(False, 'cuda:0'))
            for bad in ('true', 1, {}, None):
                with self.assertRaises(ValueError):
                    open_focus(bad, 'cuda:0')


class RegistrationTests(unittest.TestCase):
    def test_two_speakers_in_enrollment_are_rejected_before_extraction(self):
        from unittest.mock import Mock
        from voice_studio.speaker_focus import create_features
        graph, encoder = Mock(), Mock()
        encoder.encode.side_effect = np.eye(192,dtype='float32')[:2]
        x = np.random.default_rng(23).normal(0,.04,144000).astype('float32')
        with self.assertRaisesRegex(ValueError, '一人'):
            create_features(x, np.ones(900), graph, encoder)
        graph.run.assert_not_called()

    def test_silence_noise_clip_and_wrong_mic_rejected(self):
        from voice_studio.speaker_focus import select_sample
        rng = np.random.default_rng(200)
        for audio, speech in [(np.zeros(144000), 1.), (np.ones(144000), 1.),
                              (rng.normal(size=144000)*.015, 0.),
                              (rng.normal(size=144000)*.9, 1.),
                              (np.full(144000,np.nan), 1.), (np.ones(47000)*.15, 1.)]:
            with self.assertRaises(ValueError):
                select_sample(audio.astype('float32'), np.full(len(audio)//160, speech))

    def test_three_seconds_selected_within_spoken_segment(self):
        from voice_studio.speaker_focus import select_sample
        t = np.arange(144000)
        x = (.04*np.sin(t*.16)).astype('float32')
        x[:32000] = 0
        prob = np.ones(len(x)//160)
        prob[:200] = 0
        cut = select_sample(x, prob)
        self.assertEqual(cut.shape, (48000,))
        self.assertGreater(float(np.std(cut[:16000])), .02)
        self.assertFalse(np.shares_memory(x,cut))


class StreamTests(unittest.TestCase):
    def test_after_pause_identity_is_checked_again_before_publishing(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Echo:
            delay = 0
            def reset(self): pass
            def process(self, x): return x
        f = SpeakerFocus(Echo(), lambda x: .85 if np.max(x) > .02 else .18)
        mine = np.full(1920, .03, np.float32)
        other = np.full(1920, -.03, np.float32)
        for _ in range(9):
            y = f.process16(mine)
        self.assertGreater(np.max(y), .02)
        for _ in range(2):
            f.process16(mine * 0.)
        for _ in range(8):
            np.testing.assert_array_equal(f.process16(other), np.zeros_like(other))
        f.reset()
        self.assertEqual(f.snapshot()['blocks'], 0)
        self.assertEqual(f.snapshot()['muted_blocks'], 0)

    def test_recent_disagreement_closes_gate_even_during_hold(self):
        from voice_studio.speaker_focus import IdentityGate
        g = IdentityGate()
        self.assertFalse(g.observe(.38, .95, .12))
        self.assertTrue(g.observe(.67, .86, .12))
        self.assertTrue(g.observe(.46, .8, .12, recent=.26))
        self.assertFalse(g.observe(.41, .8, .12, recent=.06))
        self.assertFalse(g.observe(.43, .8, .12, recent=.08))
        with self.assertRaises(ValueError):
            g.observe(.7, .95, .12, recent=float('nan'))

    def test_direct_16k_path_does_not_load_scipy_or_openblas_in_live_control_thread(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Echo:
            delay = 0
            def reset(self): pass
            def process(self, x): return x
        with patch('voice_studio.speaker_focus.RateAdapter', side_effect=AssertionError('late native import')):
            f = SpeakerFocus(Echo(), lambda x: .75)
            f.process16(np.ones(1920, np.float32)*.03)
            f.reset()

    def test_verification_does_not_receive_underdetermined_100ms_windows(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Echo:
            delay = 0
            def reset(self): pass
            def process(self, x): return x
        lengths = []
        f = SpeakerFocus(Echo(), lambda x: lengths.append(len(x)) or .75)
        for _ in range(5):
            f.process16(np.ones(1600,np.float32)*.04)
        self.assertTrue(lengths)
        self.assertGreaterEqual(min(lengths), 1920)

    class EchoNet:
        def run(self, _, arg):
            from voice_studio.speaker_focus import WINDOW_SQUARED
            wav = arg['wav'][0]
            frames = np.lib.stride_tricks.sliding_window_view(wav, 512)[::128]
            return [-frames[None] * WINDOW_SQUARED, arg['h']+1, arg['c']+1]

    def test_overlap_add_has_fixed_delay_for_variable_blocks_and_no_replays(self):
        from voice_studio.speaker_focus import Separator
        sep = Separator(self.EchoNet(), features())
        x = np.random.default_rng(33).normal(0, .05, 28000).astype('float32')
        y = np.concatenate([sep.process(c) for c in np.split(x,[1280,3200,6400,9040,16000,22000])])
        self.assertEqual(y.shape,x.shape)
        np.testing.assert_allclose(y[:sep.delay], 0, atol=1e-7)
        np.testing.assert_allclose(y[sep.delay:],x[:-sep.delay],atol=1.e-6)
        sep.reset()
        np.testing.assert_array_equal(sep.process(np.zeros(3200, np.float32)), np.zeros(3200))

    def test_invalid_separator_stops_instead_of_returning_input(self):
        from voice_studio.speaker_focus import Separator
        net = self.EchoNet()
        sep = Separator(net, features())
        for bad in (np.zeros((1600,1),np.float32), np.full(400,np.nan,np.float32)):
            with self.assertRaises(ValueError):
                sep.process(bad)
        with patch.object(net, 'run', side_effect=RuntimeError('lost')):
            with self.assertRaises(RuntimeError):
                sep.process(np.ones(3200, np.float32)*.02)

    def test_unmatched_ongoing_speaker_cannot_pass_with_one_similar_syllable(self):
        from voice_studio.speaker_focus import IdentityGate
        g = IdentityGate()
        for _ in range(8):
            self.assertFalse(g.observe(.25, .86, .12, recent=.22))
        self.assertFalse(g.observe(.46, .85, .12, recent=.31))
        self.assertFalse(g.observe(.32, .95, .12, recent=.26))
        self.assertFalse(g.observe(.45, .85, .12, recent=.36))
        self.assertTrue(g.observe(.47, .84, .12, recent=.31))
        g.reset()
        self.assertTrue(g.observe(.46, .92, .12))
        g.reset()
        for _ in range(8):
            self.assertFalse(g.observe(.23, .86, .12, recent=.22))
        self.assertTrue(g.observe(.63, .66, .12))

    def test_extra_identity_evidence_can_recover_overlapping_words_only(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Extract:
            delay = 0
            def reset(self): pass
            def process(self, x):
                return np.full_like(x, .026)
        def render(mixture, recent=.24, context=.56):
            spans = []
            def score(x):
                spans.append(len(x))
                if len(x) > 12800:
                    return context
                return recent if len(x) <= 5760 else .35
            proc = SpeakerFocus(Extract(), score)
            for _ in range(14):
                out = proc.process16(mixture)
            return out, spans
        # A rolling 800 ms match is ambiguous. Longer context must not
        # override the regular decision if the input is just one voice.
        single = np.full(1920, .04, np.float32)
        out, spans = render(single)
        self.assertFalse(np.any(out))
        self.assertLessEqual(max(spans), 12800)
        mixed = single + np.tile(np.array([-.026, .026], np.float32), 960)
        out, spans = render(mixed)
        self.assertGreater(float(out.mean()), .025)
        self.assertGreater(max(spans), 12800)
        self.assertLessEqual(max(spans), 21120)
        self.assertFalse(np.any(render(mixed, recent=.08)[0]))
        self.assertFalse(np.any(render(mixed, context=.25)[0]))
        with self.assertRaises(ValueError):
            render(mixed, context=float('nan'))

    def test_supplemental_identity_cannot_follow_a_pause_or_restart(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Extract:
            delay = 0
            def reset(self): pass
            def process(self, x):
                return np.abs(x) * .0 + (.02 if np.any(x) else .0)
        spans = []
        def score(x):
            spans.append(len(x))
            return .61 if len(x) > 12800 else .33
        proc = SpeakerFocus(Extract(), score)
        mixed = np.tile(np.array([.01,.05], np.float32), 960)
        for _ in range(12):
            proc.process16(mixed)
        self.assertTrue(proc.gate.active)
        for _ in range(4):
            proc.process16(np.zeros_like(mixed))
        spans.clear()
        for _ in range(5):
            self.assertFalse(np.any(proc.process16(mixed)))
        self.assertLessEqual(max(spans), 12800)
        proc.reset()
        self.assertEqual(len(proc.history), 0)
        self.assertFalse(np.any(proc.process16(mixed)))

    def test_back_to_back_turns_can_close_while_long_history_still_matches(self):
        from voice_studio.speaker_focus import IdentityGate
        g = IdentityGate()
        self.assertTrue(g.observe(.69, 1.1, .2))
        self.assertTrue(g.observe(.55, 1.0, .2))
        self.assertFalse(g.observe(.34, .98, .2, recent=.22))
        self.assertFalse(g.observe(.31, .95, .2, recent=.21))
        g.reset()
        self.assertTrue(g.observe(.69, 1.1, .2))
        # Quiet target consonants must keep their hold time.
        self.assertTrue(g.observe(.34, .30, .2, recent=.22))
        self.assertTrue(g.observe(.70, .9, .2))

    def test_long_rejection_requires_consistent_identity_before_reopening(self):
        from voice_studio.speaker_focus import IdentityGate
        g = IdentityGate()
        for _ in range(15):
            self.assertFalse(g.observe(.18, .95, .12, recent=.16))
        self.assertFalse(g.observe(.42, .9, .12, recent=.30))
        self.assertFalse(g.observe(.46, .9, .12, recent=.31))
        self.assertTrue(g.observe(.48, .9, .12, recent=.32))

    def test_quiet_turn_boundary_refreshes_recurrent_state_without_losing_alignment(self):
        from voice_studio.speaker_focus import Separator
        sep = Separator(self.EchoNet(), features())
        x = np.random.default_rng(75).normal(0, .05, (5,1920)).astype('float32')
        x[2:4] = 0
        result = []
        for i, block in enumerate(x):
            result.append(sep.process(block))
            if i == 2:
                self.assertGreater(float(sep.h[0,0,0]), 1.)
            if i == 3:
                self.assertLessEqual(float(sep.h[0,0,0]), 1.)
        np.testing.assert_allclose(np.concatenate(result)[sep.delay:],x.ravel()[:-sep.delay],atol=1.e-6)

    def test_only_isolated_pcm_passes_and_identity_errors_stop(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Extract:
            delay = 0
            def reset(self): pass
            def process(self, x):
                return np.ones_like(x)*.012
        x = np.ones(3200,np.float32)*.04
        profile = SpeakerFocus(Extract(), lambda a: .05)
        for _ in range(9):
            np.testing.assert_array_equal(profile.process16(x), np.zeros_like(x))
        profile.score = lambda a: .87
        for _ in range(4):
            out = profile.process16(x)
            self.assertLessEqual(float(np.max(out)), .01201)
        self.assertGreater(float(out.mean()),.011)
        profile.score = lambda a: float('nan')
        with self.assertRaises(ValueError):
            profile.process16(x)

    def test_no_false_open_and_short_score_dip_does_not_cut_words(self):
        from voice_studio.speaker_focus import IdentityGate
        g = IdentityGate()
        self.assertFalse(g.observe(.11, .8, .12))
        self.assertTrue(g.observe(.80, .96, .12))
        self.assertTrue(g.observe(.15, .75, .12))
        self.assertTrue(g.observe(.66, .72, .12))
        for _ in range(6):
            result = g.observe(.05, .7, .12)
        self.assertFalse(result)
        self.assertFalse(g.observe(.85, .015, .12))
        g.reset()
        self.assertFalse(g.observe(.20, .94, .12))

    def test_48k_resampler_is_continuous_and_channel_independent(self):
        from voice_studio.speaker_focus import RateAdapter
        x = np.random.default_rng(99).normal(0, .04, 9600*4).astype('float32')
        full = RateAdapter()
        y = full.up(full.down(x))
        chunks = RateAdapter()
        other = np.concatenate([chunks.up(chunks.down(a)) for a in np.split(x,4)])
        self.assertEqual(other.dtype,np.float32)
        self.assertEqual(other.shape, x.shape)
        np.testing.assert_allclose(other, y, atol=1e-6)
        chunks.reset()
        np.testing.assert_array_equal(chunks.up(chunks.down(np.zeros_like(x))),np.zeros_like(x))

    def test_recent_activity_distinguishes_quiet_filtered_and_admitted_without_scores(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Echo:
            delay = 0
            def reset(self): pass
            def process(self, x): return x
        focus = SpeakerFocus(Echo(), lambda x: .17)
        quiet = np.zeros(1920, np.float32)
        voice = np.full(1920, .031, np.float32)
        self.assertEqual(focus.snapshot()['activity'], 'quiet')
        for _ in range(5):
            focus.process16(voice)
        self.assertEqual(focus.snapshot()['activity'], 'muted')
        focus.score = lambda x: .72
        focus.process16(voice)
        self.assertEqual(focus.snapshot()['activity'], 'passed')
        self.assertNotIn('score', focus.snapshot())
        for _ in range(8):
            focus.process16(quiet)
        self.assertEqual(focus.snapshot()['activity'], 'quiet')
        focus.process16(voice)
        focus.reset()
        self.assertEqual(focus.snapshot()['activity'], 'quiet')
