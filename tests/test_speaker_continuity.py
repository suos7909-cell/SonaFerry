"""Realtime continuity, attenuation and settings contracts for both engines."""
import io
import os
from pathlib import Path
import queue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio.speaker_focus import FocusHops, SpeakerFocus, open_focus
from voice_studio.speaker_profile import SpeakerProfile


class EchoSeparator:
    delay = 0
    amount = 1.
    def reset(self):
        pass

    def process(self, x):
        return self.amount*x


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.level = .63
        self.sep = EchoSeparator()
        self.f = SpeakerFocus(self.sep, lambda x: self.level, mode='continuous')
        self.voice = np.sin(np.arange(1920, dtype=np.float32)*.097)*.033
        self.quiet = self.voice*0

    def test_brief_identity_dips_and_quiet_syllable_do_not_split_a_phrase(self):
        for frames in (1920, 3200):
            self.f.reset()
            block = np.resize(self.voice, frames)
            self.level = .64
            for _ in range(6):
                self.f.process16(block)
            self.level = .13
            for i in range(7680//frames):
                self.f.process16(block*(.04 if i==0 else 1.))
                self.assertGreater(self.f.mask.min(), .85)
            self.level = .47
            self.f.process16(block)
            self.assertGreater(self.f.mask.min(), .85)

    def test_sustained_disagreement_fades_once_after_conversion(self):
        for _ in range(6):
            self.f.process16(self.voice)
        self.level = .13
        masks = []
        for _ in range(20):
            pre_model = self.f.process16(self.voice)
            masks.append(self.f.mask.copy())
        self.assertLess(np.abs(np.diff(np.concatenate(masks))).max(), .002)
        self.assertGreater(self.f.mask.min(), 0.)
        self.assertLess(self.f.mask.max(), .11)
        self.assertGreater(np.std(pre_model), np.std(self.voice)*.8)
        state = self.f.snapshot()
        self.assertEqual(state['mode'], 'continuous')
        self.assertEqual(state['activity'], 'reduced')
        self.assertGreater(state['reduced_blocks'], 0)
        self.assertNotIn('score', state)

    def test_a_pause_expires_the_previous_match_and_does_not_delay_the_audio(self):
        for _ in range(6):
            self.f.process16(self.voice)
        for _ in range(5):
            self.f.process16(self.quiet)
        self.assertFalse(self.f.mask.any())
        self.level = .08
        np.testing.assert_array_equal(self.f.process16(self.voice), self.quiet)
        self.f.process16(self.voice)
        self.assertLess(float(self.f.mask.max()), .5)
        for _ in range(7):
            self.f.process16(self.voice)
        self.assertLess(float(self.f.mask.max()), .1)
        self.assertEqual(self.f.snapshot()['buffer_ms'], 120)

    def test_partial_extraction_does_not_erase_a_confident_syllable(self):
        for _ in range(4):
            self.f.process16(self.voice)
        self.sep.amount = .01
        self.f.process16(self.voice)
        y = self.f.process16(self.voice)
        self.assertGreater(np.std(y), .12*np.std(self.voice))
        self.assertLess(np.std(y), .8*np.std(self.voice))
        self.assertGreater(self.f.mask[-1], .9)

    def test_moderately_similar_bystander_cannot_unlock_by_waiting(self):
        self.level = .412
        for _ in range(22):
            self.f.process16(self.voice)
        for similarity in [.44,.45,.41,.48,.46,.43,.46,.45,.38]:
            self.level = similarity
            self.f.process16(self.voice)
            self.assertLess(self.f.mask[-1], .25)

    def test_similar_opening_is_not_a_match_for_a_whole_sentence(self):
        for similarity in [.46,.445,.474,.50,.49,.43,.41,.48,.43,.47,.43,.42,.43,.45]:
            self.level = similarity
            self.f.process16(self.voice)
        self.assertLess(self.f.mask[-1], .22)

    def test_overlap_evidence_uses_more_than_the_current_syllable(self):
        self.level = .39
        for i in range(14):
            self.sep.amount = .28 if i%3 else 1.
            self.f.process16(self.voice)
        self.assertGreater(self.f.mask[-1], .65)

    def test_weak_initial_syllables_and_breath_do_not_erase_a_word(self):
        self.level = .17
        for _ in range(6):
            self.f.process16(self.voice)
            if self.f.blocks >= 3:
                self.assertGreater(self.f.mask[-1], .25)
        self.level = .65
        for _ in range(6):
            self.f.process16(self.voice)
        self.f.process16(self.voice*.01)
        self.f.process16(self.voice)
        self.assertGreater(self.f.mask[-1], .8)

    def test_initial_protection_is_consistent_across_120_and_200ms_frames(self):
        from voice_studio.speaker_focus import ContinuityGate
        for hop in (.12, .20):
            g = ContinuityGate()
            for _ in range(round(.72/hop)):
                self.assertGreater(g.observe(.17,hop), .3)
            self.assertLess(g.observe(.17,hop), .1)

    def test_use_full_reading_for_longer_context_without_increasing_latency(self):
        self.f.long_score = Mock(return_value=.66)
        self.level = .16
        for _ in range(14):
            self.f.process16(self.voice)
        self.f.long_score.assert_called()
        self.assertGreater(self.f.mask[-1], .9)
        self.assertEqual(self.f.snapshot()['buffer_ms'], 120)

    def test_steady_room_noise_between_speakers_resets_the_turn(self):
        rng = np.random.default_rng(27)
        def room():
            return rng.normal(0., .0018, len(self.voice)).astype('float32')
        for _ in range(12):
            self.f.process16(self.voice+room())
        self.level = .11
        for _ in range(6):
            self.f.process16(room())
        self.assertEqual(self.f.mask[-1], 0.)
        self.assertEqual(self.f.continuity.hold, 0.)
        for _ in range(3):
            self.f.process16(self.voice+room())
        self.assertGreater(self.f.mask[-1], .30)
        self.assertLess(self.f.mask[-1], .50)

    def test_gradually_improving_identity_does_not_collapse_between_windows(self):
        for similarity in [.15,.21,.28,.32,.39,.43,.47,.49,.51,.62]:
            self.level = similarity
            self.f.process16(np.resize(self.voice, 3200))
            if self.f.blocks > 2:
                self.assertGreater(self.f.mask[-1], .28)

    def test_priority_keeps_a_matched_talker_level_through_a_one_second_dip(self):
        for n in (1920, 3200):
            self.f.reset()
            self.level = .67
            voice = np.resize(self.voice, n)
            for _ in range(6):
                self.f.process16(voice)
            self.level = .08
            for _ in range(16000//n):
                self.f.process16(voice)
                self.assertGreater(self.f.mask.min(), .96)
            self.level = .67
            self.f.process16(voice)
            self.assertGreater(self.f.mask.min(), .96)

    def test_likely_speaker_opens_at_audible_level_and_eases_up_to_unity(self):
        self.level = .405
        for _ in range(4):
            self.f.process16(self.voice)
        self.assertGreater(self.f.mask[-1], .60)
        self.level = .67
        self.f.process16(self.voice)
        self.assertLess(np.abs(np.diff(self.f.mask)).max(), .0008)
        self.assertEqual(self.f.mask[-1], 1.)

    def test_recognised_voice_gets_back_quiet_consonants_before_conversion(self):
        for _ in range(5):
            self.f.process16(self.voice)
        self.sep.amount = .03
        self.f.process16(self.voice)
        for _ in range(3):
            y = self.f.process16(self.voice)
        self.assertGreater(np.std(y), .46*np.std(self.voice))

    def test_separated_speech_is_preserved_without_unnecessary_bleed(self):
        self.sep.amount = .92
        for _ in range(6):
            pre = self.f.process16(self.voice)
        np.testing.assert_allclose(pre, self.voice*.92, atol=1.e-7)

    def test_invalid_evidence_cannot_open_a_fallback_path(self):
        self.level = float('nan')
        with self.assertRaises(ValueError):
            for _ in range(4):
                self.f.process16(self.voice)
        with self.assertRaises(ValueError):
            self.f.set_mode('off')
        self.assertEqual(self.f.mode, 'continuous')

    def test_live_switch_keeps_hop_alignment_and_strict_mode_rejects_guests(self):
        hops = FocusHops(self.f)
        self.level = .07
        for _ in range(8):
            hops.push(self.voice)
            hops.protect(self.voice)
        hops.push(self.voice)
        expected = self.f.mask.copy()
        self.f.set_mode('strict')
        hops.push(self.voice)
        np.testing.assert_array_equal(hops.protect(self.voice), self.voice*expected)
        hops.protect(self.voice)
        for _ in range(3):
            np.testing.assert_array_equal(hops.push(self.voice), self.quiet)
            np.testing.assert_array_equal(hops.protect(self.voice), self.quiet)
        self.assertEqual(self.f.snapshot()['activity'], 'muted')
        self.f.set_mode('continuous')
        self.level = .68
        for _ in range(4):
            hops.push(self.voice)
            z = hops.protect(self.voice)
        np.testing.assert_allclose(z, self.voice, atol=1e-5)
        self.f.reset()
        self.assertEqual(self.f.snapshot()['mode'], 'continuous')
        self.assertEqual(self.f.snapshot()['reduced_blocks'], 0)


class ModeTests(unittest.TestCase):
    def test_mode_defaults_to_continuity_and_never_rewrites_an_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = SpeakerProfile(tmp)
            profile.path.write_bytes(b'test-only')
            self.assertEqual(profile.mode(), 'continuous')
            profile.set_mode('strict')
            self.assertEqual(SpeakerProfile(tmp).mode(), 'strict')
            with self.assertRaises(ValueError):
                profile.set_mode('disable')
            self.assertEqual(profile.mode(), 'strict')
            self.assertEqual(profile.path.read_bytes(), b'test-only')
            profile.mode_path.write_text('broken')
            self.assertEqual(profile.mode(), 'strict')

    def test_both_engines_open_with_the_persisted_setting(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, VOICE_STUDIO_USER_DATA=tmp), \
                patch.object(SpeakerProfile, 'samples', return_value={'standard': b'fixture'}), \
                patch('voice_studio.speaker_focus.deserialize',return_value={}), \
                patch('voice_studio.speaker_focus.load_models', return_value=(Mock(), Mock())), \
                patch('voice_studio.speaker_focus.create_focus') as create:
            for mode in ('continuous', 'strict'):
                SpeakerProfile(tmp).set_mode(mode)
                open_focus(True, 'cpu')
                self.assertEqual(create.call_args.kwargs.get('mode'), mode)

    def test_xvc_control_accepts_only_the_two_filter_modes(self):
        from voice_studio.xvc_live import watch_control
        received, stopped = [], []
        stream = io.StringIO('{"command":"speaker_mode","mode":"strict"}\n'
                             '{"command":"speaker_mode","mode":"off"}\n'
                             '{"command":"speaker_mode","mode":"continuous"}\nstop\n')
        watch_control(stream, stopped.append, request_speaker_mode=received.append)
        self.assertEqual(received, ['strict', 'continuous'])
        self.assertEqual(stopped, ['stdin_stop'])

    def test_library_mode_change_uses_processing_thread(self):
        from voice_studio.worker import Session
        focus = Mock()
        s = SimpleNamespace(commands=queue.Queue(), kernel=SimpleNamespace(speaker_focus=focus))
        s.commands.put(dict(command='speaker_mode', mode='strict'))
        Session._parameters(s)
        focus.set_mode.assert_called_once_with('strict')
