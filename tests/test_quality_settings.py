"""Workstation quality settings must not replace the user's voice or routing."""
from dataclasses import asdict
import importlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from voice_studio.domain import AudioSettings, SettingsStore, runtime_settings


class QualitySettingsTests(unittest.TestCase):
    def test_new_profiles_use_cuda_clear_history_and_full_precision(self):
        value = AudioSettings().validate()
        self.assertEqual(value.component, 'cuda13')
        self.assertEqual(value.extra_time, 1.5)
        self.assertEqual(value.inference_precision, 'float32')
        self.assertEqual((value.block_time, value.crossfade_time, value.f0method), (.2, .04, 'rmvpe'))

    def test_workstation_preset_changes_only_quality_fields(self):
        policy = importlib.import_module('voice_studio.quality_settings')
        previous = AudioSettings(model_id='free_male', pitch=-7, formant=.1,
                                 input_key='mic', output_key='feed', monitor_key='phones',
                                 route_mode='cable', component='cpu', extra_time=.5,
                                 block_time=.3, crossfade_time=.02, f0method='pm')
        original = asdict(previous)
        updated = policy.workstation_settings(previous)
        self.assertIsNot(updated, previous)
        self.assertEqual(asdict(previous), original)
        allowed = {'component', 'device_index', 'extra_time', 'block_time', 'crossfade_time', 'f0method', 'inference_precision'}
        self.assertEqual({k: v for k, v in asdict(updated).items() if k not in allowed},
                         {k: v for k, v in original.items() if k not in allowed})
        self.assertEqual((updated.component, updated.extra_time, updated.inference_precision),
                         ('cuda13', 1.5, 'float32'))
        self.assertEqual((updated.block_time, updated.crossfade_time, updated.f0method), (.2, .04, 'rmvpe'))

    def test_legacy_explicit_context_and_backend_stay_until_preset_is_applied(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            path.write_text(json.dumps(dict(component='cpu', extra_time=.5, pitch=-7)), encoding='utf8')
            value = SettingsStore(Path(folder)).load()
            self.assertEqual((value.component, value.extra_time, value.pitch), ('cpu', .5, -7))
            self.assertEqual(value.inference_precision, 'float32')

    def test_precision_only_crosses_a_worker_protocol_that_supports_quality_controls(self):
        value = AudioSettings()
        self.assertNotIn('inference_precision', runtime_settings(value))
        self.assertEqual(runtime_settings(value, include_quality_controls=True)['inference_precision'], 'float32')

    def test_unrecognized_precision_cannot_reach_inference(self):
        with self.assertRaisesRegex(ValueError, '精度'):
            AudioSettings(inference_precision='int8').validate()

    def test_malformed_optional_precision_does_not_discard_saved_microphone(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'settings.json'
            path.write_text(json.dumps(dict(input_key='my-mic', pitch=-7,
                                            inference_precision=['invalid'])), encoding='utf8')
            value = SettingsStore(Path(folder)).load()
            self.assertEqual((value.input_key, value.pitch), ('my-mic', -7))
            self.assertEqual(value.inference_precision, 'float32')


if __name__ == '__main__':
    unittest.main()
