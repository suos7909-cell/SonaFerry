"""Natural-mode interaction tests; model and audio devices are never opened."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from PySide6.QtCore import QObject, Signal
from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication
from voice_studio.ui import MainWindow
from voice_studio.web_studio import StudioBridge
from voice_studio.xvc_mode import NaturalMode


class FakeBridge(QObject):
    message = Signal(dict)
    failed = Signal(str)
    busy = Signal(bool)
    def __init__(self, parent=None, **kwargs):
        super().__init__(parent)
        self.active = False
        self.calls = []
    def start(self, input_key, sink_spec, device_index=0, **kwargs):
        self.options = kwargs
        self.calls.append((input_key, sink_spec, device_index))
        self.active = True
        return True
    def stop(self):
        self.calls.append('stop')
        return True
    def close(self):
        self.active = False
        return True
    def set_monitor(self, output_key):
        self.calls.append(('monitor', output_key))
        return True


class NaturalModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, VOICE_STUDIO_USER_DATA=self.temp.name)
        self.env.start()
        self.availability = patch('voice_studio.xvc_mode.availability', return_value={'ready': True, 'reason': ''})
        self.availability.start()
        self.factory = patch('voice_studio.xvc_mode.make_bridge', side_effect=lambda parent: FakeBridge(parent))
        self.factory.start()
        self.window = MainWindow(auto_probe=False)
        self.window.startup_timer.stop()
        self.window.license_timer.stop()
        self.mode = self.window.natural_mode
        self.controller = StudioBridge(self.window)
        self.controller.ready = True

    def tearDown(self):
        self.mode.close()
        self.window.running = self.window.loading = self.window.stopping = False
        self.window.probing = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.factory.stop()
        self.availability.stop()
        self.env.stop()
        self.temp.cleanup()

    def prepare_route(self):
        selected = {'key': 'physical-key', 'classification': 'physical', 'identity_status': 'resolved',
                    'endpoint_flow': 1, 'hostapi_name': 'Windows WASAPI'}
        self.window.audio_sink = {'kind': 'voxmod-audio-feed-v1', 'capture_endpoint_id': 'feed'}
        p = patch.object(self.window, 'selected_audio_device', return_value=selected)
        p.start(); self.addCleanup(p.stop)
        p = patch.object(self.window, 'feed_route_ready', return_value=True)
        p.start(); self.addCleanup(p.stop)
        return selected

    def test_selected_reference_routes_to_matching_id_and_then_switches_back(self):
        from dataclasses import replace
        self.prepare_route()
        initial = replace(self.window.selected,weights=__file__)
        model = replace(initial, id='local_'+'a'*32, name='自己的男声', gender='male',
                        version='xvc', index=None)
        self.window.models.append(model)
        self.window.select_model(model)
        self.assertTrue(self.mode.selected)
        self.assertEqual(self.mode.snapshot()['reference_id'],model.id)
        self.assertEqual(self.mode.snapshot()['reference'],model.name)
        self.assertTrue(self.mode.start())
        self.assertEqual(self.mode.bridge.options['reference_id'],model.id)
        self.mode.bridge.active = False
        self.window.loading = False
        self.window.select_model(initial)
        self.assertFalse(self.mode.selected)
        self.assertEqual(self.window.selected.id,initial.id)

    def test_game_mode_supports_a_paired_virtual_cable(self):
        self.prepare_route()
        self.window.audio_sink = None
        with patch.object(self.window,'selected_standard_route',return_value=(
                {'key':'cable-out'}, {'key':'cable-in'}, 0)):
            self.assertTrue(self.mode.readiness()['output']['ready'])
            self.assertTrue(self.mode.start())
            self.assertEqual(self.mode.bridge.calls[0][1], {'kind':'paired-wasapi','output_key':'cable-out'})

    def test_explicit_monitor_can_run_alone_without_a_game_route(self):
        self.prepare_route()
        self.window.audio_sink = None
        with patch.object(self.window,'selected_standard_route',return_value=None), \
             patch.object(self.mode,'preferred_monitor',return_value='headphones'):
            self.assertTrue(self.mode.toggle_monitor())
        self.assertEqual(self.mode.bridge.calls[0][1], {'kind':'monitor-only','output_key':'headphones'})
        self.assertIsNone(self.mode.bridge.options['monitor_key'])
        self.mode.handle({'event':'state','state':'running'})
        self.assertTrue(self.mode.monitor_snapshot()['active'])
        self.assertTrue(self.mode.toggle_monitor())
        self.assertIn('stop',self.mode.bridge.calls)

    def test_prepared_install_defaults_to_natural_without_changing_voice_settings(self):
        self.assertTrue(self.mode.selected)
        before = self.window.selected.id, self.window.settings.pitch
        self.mode.choose('library')
        self.mode.choose('natural')
        self.assertEqual(before, (self.window.selected.id, self.window.settings.pitch))

    def test_start_routes_only_to_new_engine_and_old_parameters_are_not_sent(self):
        self.prepare_route()
        with patch.object(self.window.bridge, 'request') as legacy, patch.object(self.window.bridge, 'send') as params:
            self.window.toggle_start()
            self.assertTrue(self.window.loading)
            self.assertEqual('physical-key', self.mode.bridge.calls[0][0])
            self.window.running = True
            self.window.commit_parameters()
            legacy.assert_not_called()
            params.assert_not_called()

    def test_missing_virtual_route_never_starts_model(self):
        self.window.audio_sink = None
        with patch.object(self.window, 'show_error'):
            self.assertFalse(self.mode.start())
        self.assertIsNone(self.mode.bridge)
        self.assertFalse(self.window.loading)

    def test_active_session_cannot_switch_engine(self):
        self.window.loading = True
        with self.assertRaisesRegex(ValueError, '停止'):
            self.mode.choose('library')
        self.assertTrue(self.mode.selected)

    def test_stop_waits_for_process_idle_before_unlocking_controls(self):
        self.prepare_route()
        self.mode.start()
        self.window.stop()
        self.assertTrue(self.window.stopping)
        self.assertEqual('stop', self.mode.bridge.calls[-1])
        self.mode.handle({'event': 'stopped', 'cleanup_complete': True})
        self.assertTrue(self.window.stopping)
        self.mode.monitor_message = '正在返听变声后的声音，不保存录音。'
        self.mode.bridge.active = False
        self.mode.handle({'event': 'state', 'state': 'idle'})
        self.assertFalse(self.window.stopping)
        self.assertFalse(self.window.loading)
        self.assertNotIn('正在返听', self.mode.monitor_snapshot()['message'])

    def test_stale_running_message_cannot_undo_stopping(self):
        self.prepare_route(); self.mode.start(); self.mode.stop()
        self.mode.handle({'event': 'state', 'state': 'running', 'device': 'GPU'})
        self.assertTrue(self.window.stopping)
        self.assertFalse(self.window.running)

    def test_autonomous_stopping_keeps_device_scene_locked_until_process_exit(self):
        self.prepare_route(); self.mode.start()
        self.window.running, self.window.loading = True, False
        self.mode.handle({'event': 'state', 'state': 'stopping'})
        self.assertTrue(self.window.stopping)
        self.assertFalse(self.window.device_scenes._idle())
        self.assertEqual('stopping', self.controller.snapshot()['run']['phase'])

    def test_library_ear_return_is_enabled_when_supported_model_is_running(self):
        self.mode.choose('library')
        self.window.bridge.supports_dynamic_monitor = True
        self.window.running = True
        self.window.update_actions()
        self.assertTrue(self.window.record_button.isEnabled())
        self.assertEqual('开启耳返', self.window.record_button.text())

    def test_old_idle_worker_is_released_before_the_new_model_starts(self):
        self.prepare_route()
        previous = self.window.bridge
        with patch.object(previous.process, 'state', side_effect=[QProcess.Running, QProcess.NotRunning]), \
                patch.object(previous, 'close') as closed:
            self.assertTrue(self.mode.start())
        closed.assert_called_once()
        self.assertIsNot(previous, self.window.bridge)

    def test_natural_readiness_does_not_require_old_hubert_assets(self):
        self.prepare_route()
        self.window.registry.assets = Path(self.temp.name) / 'missing-rvc-assets'
        ready = self.controller.readiness_state()
        self.assertTrue(ready['resources']['ready'])
        self.assertTrue(ready['model']['ready'])

    def test_snapshot_publishes_mode_without_paths_and_unused_controls_are_disabled(self):
        self.window.update_actions()
        state = self.controller.snapshot()
        self.assertEqual('natural', state['voice_engine']['selected'])
        self.assertNotIn('path', json.dumps(state['voice_engine']))
        self.assertFalse(state['sliders']['pitch']['enabled'])
        self.assertTrue(state['combos']['monitor']['enabled'])

    def test_webchannel_can_switch_back_to_preserved_library_mode(self):
        self.controller.dispatch(json.dumps({'action': 'voice_engine', 'value': 'library'}))
        self.assertFalse(self.mode.selected)

    def test_monitor_toggle_uses_existing_model_and_waits_for_ack(self):
        self.prepare_route(); self.mode.start()
        self.window.running, self.window.loading = True, False
        with patch.object(self.mode, 'preferred_monitor', return_value='headphones'):
            self.mode.toggle_monitor()
        self.assertEqual(('monitor', 'headphones'), self.mode.bridge.calls[-1])
        self.assertTrue(self.mode.monitor_pending)
        self.mode.handle({'event': 'monitor', 'state': 'running', 'output_key': 'headphones'})
        self.assertTrue(self.mode.monitor_active)
        self.assertFalse(self.mode.monitor_pending)
        self.mode.toggle_monitor()
        self.assertEqual(('monitor', ''), self.mode.bridge.calls[-1])
        self.assertEqual(1, sum(isinstance(c, tuple) and c[0] == 'physical-key' for c in self.mode.bridge.calls))

    def test_monitor_failure_keeps_virtual_microphone_running(self):
        self.prepare_route(); self.mode.start()
        self.window.running, self.window.loading = True, False
        self.mode.monitor_pending = True
        self.mode.handle({'event': 'monitor', 'state': 'failed', 'message': 'Headphones disconnected'})
        self.assertTrue(self.window.running)
        self.assertFalse(self.mode.monitor_active)
        self.assertFalse(self.mode.monitor_pending)

    def test_missing_explicit_headphones_never_selects_a_different_output(self):
        self.window.monitor.addItem('Saved headphones disconnected', 'saved-absent')
        self.window.monitor.addItem('Different paired output', 'different-output')
        self.window.monitor.setCurrentIndex(self.window.monitor.findData('saved-absent'))
        mic = {'hardware_group': 'pair'}
        self.window.devices = [{'key': 'different-output', 'hardware_group': 'pair',
            'classification': 'physical', 'identity_status': 'resolved', 'endpoint_flow': 0,
            'hostapi_name': 'Windows WASAPI'}]
        with patch.object(self.window, 'selected_audio_device', side_effect=lambda widget, direction:
                          None if widget is self.window.monitor else mic):
            with self.assertRaisesRegex(ValueError, '不可用'):
                self.mode.preferred_monitor()
        self.assertEqual('saved-absent', self.window.monitor.currentData())


if __name__ == '__main__':
    unittest.main()
