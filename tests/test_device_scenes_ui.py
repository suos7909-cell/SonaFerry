"""Scene presentation must persist exact choices and keep the audio route intact."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from voice_studio.device_scenes_ui import SceneAppPreferences, DeviceScenesPresenter
from voice_studio.runtime import parse_endpoint_key


class SceneAppPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.raw = {'model_id': 'original-voice', 'pitch': 0, 'hostapi': 'old-api',
                    'input_key': 'original-mic', 'monitor_key': 'old-monitor',
                    'output_key': 'virtual-send', 'route_mode': 'cable',
                    'inference_precision': 'float32', 'unknown_legacy_setting': 'preserve'}
        (self.root / 'settings.json').write_text(json.dumps(self.raw), encoding='utf-8')
        self.preferences = SceneAppPreferences(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_apply_and_restore_preserve_voice_and_virtual_route(self):
        saved = self.preferences.snapshot()
        self.preferences.apply_scene({'input_endpoint_id': 'mic-headset', 'playback_endpoint_id': 'render-headset'})
        applied = json.loads((self.root / 'settings.json').read_text(encoding='utf-8'))
        self.assertEqual(parse_endpoint_key(applied['input_key']), ('Windows WASAPI', 'mic-headset', 1))
        for key in ('model_id', 'pitch', 'output_key', 'route_mode', 'inference_precision', 'unknown_legacy_setting'):
            self.assertEqual(applied[key], self.raw[key])
        self.assertEqual(applied['monitor_key'], '')
        self.preferences.restore(saved)
        self.assertEqual(json.loads((self.root / 'settings.json').read_text(encoding='utf-8')), self.raw)
        self.assertFalse((self.root / 'preview-output.json').exists())

    def test_second_file_failure_restores_both_preference_files(self):
        import voice_studio.device_scenes_ui as module
        original = module.atomic_json
        def fail_preview(path, value):
            if path.name == 'preview-output.json':
                raise OSError('disk full')
            return original(path, value)
        before = (self.root / 'settings.json').read_bytes()
        with patch.object(module, 'atomic_json', side_effect=fail_preview):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.preferences.apply_scene({'input_endpoint_id': 'mic-headset', 'playback_endpoint_id': 'render-headset'})
        self.assertEqual((self.root / 'settings.json').read_bytes(), before)
        self.assertFalse((self.root / 'preview-output.json').exists())

    def test_partial_restore_keeps_an_actionable_pending_message(self):
        owner = SimpleNamespace(state={}, revision=0, window=SimpleNamespace(add_log=Mock()),
                                _sync_widgets=Mock())
        DeviceScenesPresenter._completed(owner, {
            'summary': {'endpoints': [], 'scenes': {}, 'restore_available': True},
            'operation': 'restore', 'result': {'complete': False,
                'pending': [{'role': '0:0', 'reason': '原耳机未连接'}], 'preserved': ['1:2']}})
        self.assertIn('待恢复', owner.state['message'])
        self.assertIn('原耳机未连接', owner.state['message'])
        self.assertNotIn('原声音设置已恢复', owner.state['message'])
        self.assertTrue(owner.state['can_restore'])

    def test_new_user_snapshot_has_a_valid_audio_engine(self):
        (self.root / 'settings.json').unlink()
        saved = self.preferences.snapshot()
        self.assertEqual(saved['hostapi'], 'Windows WASAPI')
