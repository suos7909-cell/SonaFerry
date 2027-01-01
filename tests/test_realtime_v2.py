"""Causal noise control and actual latency settings, with no microphone access."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from voice_studio.domain import AudioSettings, SettingsStore, runtime_settings


class CleanupTests(unittest.TestCase):
    def setup_processor(self, mode='auto'):
        from voice_studio import voice_quality
        self.assertTrue(hasattr(voice_quality, 'VoiceCleanup'), 'Missing post-conversion quiet control')
        return voice_quality.VoiceCleanup(mode)

    def test_silent_microphone_does_not_broadcast_synthesized_buzz(self):
        processor = self.setup_processor()
        src = np.zeros(9600, np.float32)
        buzz = np.full_like(src, .065)
        np.testing.assert_array_equal(processor.apply_output(src, buzz), src)

    def test_brief_stop_and_weak_consonant_do_not_lose_speech(self):
        processor = self.setup_processor()
        src = np.full(19200, .004, np.float32)
        src[4800:9600] = 0.
        src[9600:] = .00046
        output = np.full_like(src, .08)
        y = processor.apply_output(src, output)
        self.assertGreater(np.min(y[4800:]), .076)
        self.assertLess(np.max(abs(np.diff(y))), .004)

    def test_speech_tail_decays_smoothly_and_next_utterance_recovers(self):
        p = self.setup_processor()
        frame = np.ones(9600, np.float32)
        p.apply_output(frame * .01, frame * .15)
        gap = np.concatenate([p.apply_output(frame * 0., frame * .15) for _ in range(3)])
        self.assertGreater(gap[4800], .13)
        self.assertLess(np.max(abs(gap[-480:])), .00001)
        self.assertLess(np.max(abs(np.diff(gap))), .0005)
        self.assertGreater(p.apply_output(frame * .025, frame * .08)[480], .072)

    def test_power_line_and_dc_rejected_but_voice_band_retained(self):
        t = np.arange(48000*2)/48000.
        for hz in (50, 60):
            p = self.setup_processor()
            audio = (.014*np.sin(2*np.pi*hz*t) + .008*np.sin(4*np.pi*hz*t)
                     + .018 + .008*np.sin(2*np.pi*223*t)).astype('float32')
            result = np.concatenate([p.apply_input(block) for block in np.split(audio, 20)])
            tail = result[-48000:]
            self.assertEqual(tail.dtype, np.float32)
            amplitudes = np.abs(np.fft.rfft(tail))/24000
            self.assertLess(amplitudes[0], .0001)
            self.assertLess(amplitudes[hz], .0004)
            self.assertLess(amplitudes[hz*2], .0005)
            self.assertGreater(amplitudes[223], .0075)

    def test_stationary_power_line_does_not_open_gate_at_start_or_unmute(self):
        for ms in (80, 120, 160, 200, 240, 320):
            for hz in (50, 60):
                with self.subTest(ms=ms, hz=hz):
                    p = self.setup_processor()
                    t = np.arange(ms * 48) / 48000.
                    x = (.015*np.sin(2*np.pi*hz*t+.32)+.01*np.sin(4*np.pi*hz*t-.74)+.009)
                    for _ in range(2):
                        y = p.apply_input(x.astype('float32'))
                        self.assertLess(np.max(abs(y)), .00014)
                        self.assertFalse(p.apply_output(y, np.ones_like(y)).any())
                        p.apply_input(np.zeros_like(y))

    def test_hardware_mute_does_not_turn_filter_ringing_into_speech(self):
        p = self.setup_processor()
        t = np.arange(9600)/48000.
        hum = .015*np.sin(2*np.pi*50*t) + .01*np.sin(2*np.pi*100*t) + .009
        for _ in range(8):
            p.apply_input(hum.astype('float32'))
        muted = p.apply_input(np.zeros(9600, np.float32))
        self.assertFalse(muted.any())
        self.assertFalse(p.apply_input(np.zeros_like(muted)).any())
        voice = np.sin(2*np.pi*190*t) * .05
        self.assertGreater(np.std(p.apply_input(voice)), .03)

    def test_digital_mute_inside_a_block_leaves_no_echo_and_preserves_soft_speech(self):
        for ms in (80, 120, 160, 200, 240, 320):
            for hz in (50, 60):
                with self.subTest(ms=ms, hz=hz):
                    p = self.setup_processor()
                    n = 48*ms
                    t = np.arange(n*21)/48000.
                    audio = (.015*np.sin(2*np.pi*hz*t)+.01*np.sin(4*np.pi*hz*t)+.009).astype('float32')
                    for block in np.split(audio[:20*n], 20):
                        p.apply_input(block)
                    end = n//2+29
                    last = audio[-n:].copy()
                    last[end:] = 0
                    clean = p.apply_input(last)
                    self.assertFalse(clean[end:].any())
                    self.assertLess(float(np.max(np.abs(clean[:end]))), .0003)
                    clean = p.apply_input(np.zeros(n, dtype=np.float32))
                    self.assertFalse(clean.any())
                    quiet = (.0015*np.sin(2*np.pi*174*t[:n])).astype('float32')
                    quiet[:560] = 0
                    quiet[-420:] = 0
                    out = p.apply_input(quiet)
                    self.assertFalse(out[:560].any() or out[-420:].any())
                    self.assertGreater(np.std(out[560:-420]), .00095)

    def test_unrelated_male_fundamental_is_not_notched_or_restarted(self):
        p = self.setup_processor()
        t = np.arange(48000)/48000.
        source = (.019*np.sin(2*np.pi*100*t)).astype('float32')
        converted = np.concatenate([p.apply_input(block) for block in np.split(source, 10)])
        self.assertGreater(np.std(converted[-24000:]), .012)
        self.assertLess(np.max(abs(np.diff(converted))), .001)

    def test_bypass_is_bit_exact_and_reset_forgets_activity(self):
        x = np.ones(4800, np.float32) * .1
        off = self.setup_processor('off')
        np.testing.assert_array_equal(off.apply_input(x), x)
        np.testing.assert_array_equal(off.apply_output(x*0., x), x)
        p = self.setup_processor('60')
        p.apply_output(x, x)
        p.reset()
        self.assertFalse(p.apply_output(x*0., x).any())


class RuntimeV2Tests(unittest.TestCase):
    def test_cpu_lightweight_thread_budget_is_bounded_and_leaves_game_headroom(self):
        from voice_studio.quality_settings import cpu_threads
        self.assertEqual([cpu_threads(logical, .5) for logical in (None, 1, 4, 8, 12, 32)],
                         [1, 1, 2, 4, 6, 6])
        self.assertEqual(cpu_threads(32, 1.5), 4)

    def test_computer_modes_preserve_user_choices(self):
        from voice_studio import quality_settings as qs
        self.assertTrue(hasattr(qs, 'with_latency'), 'Missing adjustable processing profiles')
        original = AudioSettings(component='cpu', pitch=7, input_key='Mic', monitor_key='Phones',
                                 model_id='voice', route_mode='cable', index_rate=.25)
        quick = qs.with_latency(original, 80)
        light = qs.with_latency(original, 120)
        quality = qs.with_latency(original, 200)
        for value in [quick, light, quality]:
            self.assertEqual((value.component, value.pitch, value.input_key, value.monitor_key,
                              value.model_id, value.route_mode, value.index_rate),
                             ('cpu',7,'Mic','Phones','voice','cable',.25))
            value.validate()
        self.assertEqual(quick.block_time, .08)
        self.assertLess(light.extra_time, quality.extra_time)
        self.assertLessEqual(quick.crossfade_time, .04)
        with self.assertRaises(ValueError):
            qs.with_latency(original, 7)

    def test_optional_cleanup_survives_restart_and_legacy_wire_stays_compatible(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = SettingsStore(root)
            (root/'settings.json').write_text(json.dumps({'input_key':'Mic', 'hum_filter':'60'}))
            value = store.load()
            self.assertEqual(getattr(value,'hum_filter',None),'60')
            store.save(value)
            self.assertEqual(runtime_settings(store.load(), include_quality_controls=True)['hum_filter'],'60')
            self.assertNotIn('hum_filter', runtime_settings(value))
            (root/'settings.json').write_text(json.dumps({'input_key':'Mic','hum_filter':'bad'}))
            self.assertEqual((store.load().input_key, store.load().hum_filter), ('Mic','auto'))
            with self.assertRaises(ValueError):
                replace(value, hum_filter='bad').validate()
