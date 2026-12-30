"""Multiple readings of one speaker, without changing legacy profiles."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from voice_studio.speaker_profile import SpeakerProfile
from test_speaker_focus import features


@unittest.skipUnless(os.name == 'nt', 'Windows user protection')
class ReadingStorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile = SpeakerProfile(folder.name)

    def test_legacy_reading_survives_second_enrollment_and_independent_replacement(self):
        p = self.profile
        original = b'mandarin-private'*150
        other = b'dialect-private'*150
        p.store(original)
        self.assertEqual(p.slots(), ('standard',))
        self.assertEqual(p.read_active(), original)
        p.replace_sample('dialect', other)
        self.assertEqual(p.slots(), ('standard','dialect'))
        self.assertEqual(p.samples(), {'standard':original,'dialect':other})
        self.assertNotIn(original[:60], p.path.read_bytes())
        self.assertNotIn(other[:60], p.path.read_bytes())
        p.replace_sample('standard', b'new')
        self.assertEqual(p.samples(), {'standard':b'new','dialect':other})
        p.enable(False)
        with self.assertRaises(ValueError):
            p.samples()
        p.remove_sample('standard')
        self.assertFalse(p.enabled())
        self.assertEqual(p.slots(), ('dialect',))
        p.enable(True)
        self.assertEqual(p.samples(), {'dialect':other})
        p.remove_sample('dialect')
        self.assertFalse(p.present())

    def test_dialect_first_then_standard_then_delete_dialect(self):
        p = self.profile
        p.replace_sample('dialect', b'first')
        self.assertEqual(p.slots(), ('dialect',))
        p.replace_sample('standard', b'second')
        p.remove_sample('dialect')
        self.assertEqual(p.slots(), ('standard',))
        self.assertEqual(p.read_active(), b'second')

    def test_atomic_failure_or_bad_input_cannot_replace_either_reading(self):
        p = self.profile
        p.store(b'old')
        p.replace_sample('dialect', b'other')
        previous = p.path.read_bytes()
        for key, data in [('guest',b'x'),('standard',b''),('dialect',None)]:
            with self.assertRaises(ValueError):
                p.replace_sample(key, data)
        with patch('voice_studio.speaker_profile.os.replace', side_effect=OSError):
            with self.assertRaises(OSError):
                p.replace_sample('dialect', b'new')
            with self.assertRaises(OSError):
                p.remove_sample('standard')
        self.assertEqual(p.path.read_bytes(), previous)
        self.assertEqual(len(list(p.path.parent.iterdir())), 1)
        p.path.write_bytes(previous[:-1])
        with self.assertRaises(ValueError):
            p.samples()

    def test_two_full_size_tensors_can_be_decrypted_and_loaded(self):
        from voice_studio.speaker_focus import serialize, deserialize
        first, second = features(), features()
        second['speaker'] = np.roll(second['speaker'], 1)
        self.profile.store(serialize(first))
        self.profile.replace_sample('dialect', serialize(second))
        data = self.profile.samples()
        np.testing.assert_array_equal(deserialize(data['standard'])['speaker'], first['speaker'])
        np.testing.assert_array_equal(deserialize(data['dialect'])['speaker'], second['speaker'])

    def test_damaged_single_reading_can_be_replaced_or_removed_without_loading_it(self):
        p = self.profile
        for slot in ('standard', 'dialect'):
            p.replace_sample(slot, b'first')
            p.path.write_bytes(p.path.read_bytes()[:-1])
            with self.assertRaises(ValueError):
                p.samples()
            p.replace_sample(slot, b'fixed')
            self.assertEqual(p.samples(), {slot: b'fixed'})
            p.path.write_bytes(p.path.read_bytes()[:-1])
            p.remove_sample(slot)
            self.assertFalse(p.present())

    def test_unreadable_sibling_is_not_discarded_on_replacement(self):
        p = self.profile
        p.store(b'mandarin')
        p.replace_sample('dialect', b'dialect')
        damaged = p.path.read_bytes()[:-1]
        p.path.write_bytes(damaged)
        with self.assertRaises(ValueError):
            p.replace_sample('dialect', b'new')
        with self.assertRaises(ValueError):
            p.remove_sample('standard')
        self.assertEqual(p.path.read_bytes(), damaged)


class ReadingVerificationTests(unittest.TestCase):
    def test_strict_checks_full_reading_on_a_weak_dialect_only_if_current_syllable_agrees(self):
        from voice_studio.speaker_focus import create_focus
        first, second = features(), features()
        second['speaker'] = second['phrase'] = np.roll(first['speaker'], 1)
        separated = np.full(1920, .02, dtype='f')
        # Very similar audio before and after separation. Strong identification
        # in the longer window must still agree with the current syllable.
        for long_score, recent, ratio, expected in [
            (.65, .26, 1., True), (.65, .04, 1., False), (.48, .26, 1., False),
            (.65, .26, .21, True), (.65, .19, .21, False), (.65, .26, .12, False),
        ]:
            def embedding(x):
                score = {5760: recent, 12800: .36, 28800: long_score}[len(x)]
                v = np.zeros(192, dtype='f')
                v[1], v[2] = score, np.sqrt(1 - score**2)
                return v
            enc = Mock()
            enc.encode.side_effect = embedding
            f = create_focus(first, Mock(), enc, alternate=second, mode='strict')
            for _ in range(16):
                f._add_evidence(separated)
            self.assertEqual(f.history.size, 28800)
            f.gate.rejected = 2.
            energy = float(separated @ separated)
            _, allowed = f._strict(separated, separated / ratio, energy, energy / ratio**2, ratio)
            self.assertEqual(bool(allowed), expected)

    def test_shared_encoder_scores_both_readings_without_averaging_them(self):
        from voice_studio.speaker_focus import create_focus
        a,b = features(),features()
        b['speaker'] = b['phrase'] = np.roll(a['speaker'],1)
        encoder = Mock()
        f = create_focus(a,Mock(),encoder,alternate=b,mode='continuous')
        x = np.full(8000,.02,'f')
        for i, expected in [(0,1.),(1,1.),(2,0.)]:
            encoder.encode.reset_mock()
            encoder.encode.return_value = np.eye(1,192,i,dtype='float32').ravel()
            self.assertAlmostEqual(float(f.score(x)),expected)
            encoder.encode.assert_called_once()
            self.assertAlmostEqual(float(f.long_score(x)),expected)
        self.assertNotIn('score', f.snapshot())
        self.assertNotIn('embedding', f.snapshot())
        self.assertEqual(f.snapshot()['readings'],2)

    def test_invalid_second_reference_prevents_inference(self):
        from voice_studio.speaker_focus import create_focus
        a,b = features(),features()
        b['phrase'].fill(np.nan)
        with self.assertRaises(ValueError):
            create_focus(a,Mock(),Mock(),alternate=b)

    def test_alternating_readings_dont_flush_staged_syllables_or_switch_on_one_vote(self):
        from voice_studio.speaker_focus import create_focus, WINDOW_SQUARED
        a,b = features(),features()
        b['speaker'] = b['phrase'] = np.roll(a['speaker'],1)
        class Net:
            def run(self, names, args):
                x=args['wav'][0]
                frm=np.lib.stride_tricks.sliding_window_view(x,512)[::128]
                return -(frm*WINDOW_SQUARED)[None],args['h'],args['c']
        for mode in ('strict','continuous'):
            encoder=Mock()
            f=create_focus(a,Net(),encoder,alternate=b,mode=mode)
            x=np.sin(np.arange(1920*38,dtype='f')*.06)*.03
            out=[]
            for i,chunk in enumerate(x.reshape(-1,1920)):
                use_alt = i == 6 or 10 <= i < 25
                encoder.encode.return_value = (b if use_alt else a)['speaker']
                out.append(f.process16(chunk))
                if i==6 or i==28:self.assertEqual(f.separator.reference,0)
                if i==15:self.assertEqual(f.separator.reference,1)
            delay=f.lookahead+f.separator.delay
            np.testing.assert_allclose(np.concatenate(out)[delay+1920:],x[1920:-delay],atol=1e-5)
            f.reset()
            self.assertEqual(f.separator.reference,0)


class SoftVoiceTests(unittest.TestCase):
    def test_quiet_connected_words_are_not_counted_as_background_or_a_new_turn(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Identity:
            delay=0
            def reset(self):pass
            def process(self,x):return x
        for n in (1920,3200):
            f=SpeakerFocus(Identity(),lambda x:.71,mode='continuous')
            t=np.arange(n,dtype='f')/16000
            syllable=(np.sin(2*np.pi*173*t)+.25*np.sin(2*np.pi*346*t))*.00076
            for _ in range(8):
                f.process16(syllable)
            self.assertGreater(f.mask.mean(),.94)
            for _ in range(4):
                f.process16(syllable*.55)
                self.assertGreater(f.mask.mean(),.94)
            self.assertEqual(f.snapshot()['activity'], 'passed')
            for _ in range(8):
                f.process16(np.zeros(n,'f'))
            self.assertFalse(f.mask.any())
            self.assertEqual(f.snapshot()['activity'], 'quiet')

    def test_unconfirmed_background_does_not_use_up_the_next_speakers_first_syllable(self):
        from voice_studio.speaker_focus import SpeakerFocus
        from test_speaker_continuity import EchoSeparator
        for n in (1920,3200):
            tone = np.sin(np.arange(n,dtype='f')*.093)
            level = .1
            f = SpeakerFocus(EchoSeparator(), lambda x:level, mode='continuous')
            for _ in range(14):
                f.process16(.002*tone)
            self.assertLess(f.mask[-1], .1)
            level = .28
            for _ in range(2):
                f.process16(.035*tone)
            self.assertGreater(f.mask.mean(), .35)
            self.assertLess(f.mask.max(), .7)
            for _ in range(14):
                f.process16(.035*tone)
            self.assertLess(f.mask[-1], .1)

    def test_steady_unvoiced_fan_is_still_quiet(self):
        from voice_studio.speaker_focus import SpeakerFocus
        class Identity:
            delay=0
            def reset(self):pass
            def process(self,x):return x
        rng=np.random.default_rng(901)
        f=SpeakerFocus(Identity(),lambda x:.03,mode='continuous')
        for _ in range(24):
            f.process16(rng.normal(0.,.00065,1920).astype('f'))
        self.assertFalse(f.mask.any())
