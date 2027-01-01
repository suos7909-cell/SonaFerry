"""Library ear return uses live model output, independent of preview files."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from PySide6.QtWidgets import QApplication
from voice_studio.ui import MainWindow
from voice_studio.web_studio import StudioBridge


class LibraryEarReturnTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, VOICE_STUDIO_USER_DATA=self.temp.name)
        self.env.start()
        self.window = MainWindow(auto_probe=False)
        self.window.startup_timer.stop()
        self.window.license_timer.stop()
        self.window.natural_mode.choose('library')
        self.controller = StudioBridge(self.window)
        self.controller.ready = True

    def tearDown(self):
        self.window.running = self.window.loading = self.window.stopping = False
        self.window.probing = self.window.route_checking = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.env.stop()
        self.temp.cleanup()

    def running(self):
        self.window.bridge.supports_dynamic_monitor = True
        self.window.running = True
        self.window.bridge.state = 'running'
        self.window.update_actions()

    def state(self):
        return self.controller.snapshot()['ear_return']

    def test_every_installed_model_has_live_ear_return_without_preview_requirement(self):
        self.running()
        models = [m for m in self.window.models if m.installed]
        self.assertGreaterEqual(len(models), 2)
        for model in models:
            with self.subTest(model=model.id):
                self.window.selected = replace(model, preview='')
                self.window.update_actions()
                self.assertTrue(self.state()['enabled'])
                self.assertTrue(self.window.record_button.isEnabled())

    def test_monitor_without_game_output_never_persists_a_fake_game_route(self):
        from types import SimpleNamespace
        w = self.window
        w.settings.route_mode='cable'
        w.settings.input_key='mic'
        w.settings.output_key='previous-output'
        w.settings.monitor_key='phones'
        mic = dict(key='mic',classification='physical',hostapi_name='Windows WASAPI',
                   identity_status='resolved', endpoint_id='mic', endpoint_state=1,endpoint_flow=1,
                   max_input_channels=1,max_output_channels=0)
        phones = dict(key='phones',classification='physical',hostapi_name='Windows WASAPI',
                      identity_status='resolved',endpoint_id='phones', endpoint_state=1,endpoint_flow=0,
                      max_input_channels=0,max_output_channels=2)
        def device(combo,kind):
            return mic if combo is w.mic else phones if combo is w.monitor else None
        component = SimpleNamespace(id='cpu',source_development=True,packaged_test_worker=False)
        with patch.object(w,'selected_audio_device',side_effect=device), \
             patch.object(w.natural_mode,'preferred_monitor',return_value='phones'), \
             patch.object(w.registry,'select',return_value=component), \
             patch.object(w.bridge,'request') as request, patch.object(w,'begin_route_check') as route, \
             patch.object(w,'runtime_resources_required',return_value=False):
            w.update_actions()
            self.assertFalse(w.start_button.isEnabled())
            self.assertTrue(self.state()['enabled'])
            self.assertTrue(w.toggle_ear_return())
            launch = request.call_args.args[1]
            route.assert_not_called()
            self.assertTrue(launch['monitor_only'])
            self.assertNotIn('audio_sink',launch)
            self.assertEqual(launch['settings']['output_key'],'phones')
            self.assertEqual(launch['settings']['monitor_key'],'')
            self.assertEqual(w.settings.output_key,'previous-output')
            w.loading=False
            self.running()
            w.library_ear_return.handle(dict(event='state',state='running'))
            self.assertTrue(self.state()['active'])
            with patch.object(w.bridge,'send') as params:
                w.commit_parameters()
                self.assertEqual(params.call_args.args[0]['settings']['output_key'],'phones')
                self.assertEqual(w.store.load().output_key,'previous-output')
            with patch.object(w,'stop') as stop:
                w.toggle_ear_return()
                stop.assert_called_once()
            w.library_ear_return.handle(dict(event='state',state='idle'))
            self.assertFalse(w.library_ear_return.standalone_key)

    def test_library_button_sends_monitor_enable_and_waits_for_actual_ack(self):
        self.running()
        with patch.object(self.window.natural_mode, 'preferred_monitor', return_value='phones'), \
                patch.object(self.window.bridge, 'send') as send:
            self.controller.dispatch(json.dumps({'action': 'ear_return'}))
        send.assert_called_once_with({'command': 'monitor', 'output_key': 'phones'})
        self.assertTrue(self.window.running)
        self.assertTrue(self.state()['pending'])
        self.assertFalse(self.state()['active'])
        self.assertFalse(self.state()['enabled'])

    def test_ack_allows_independent_off_and_model_keeps_running(self):
        self.running()
        model_id = self.window.selected.id
        self.window.on_worker({'event': 'monitor', 'state': 'running', 'output_key': 'phones'})
        self.assertTrue(self.state()['active'])
        self.assertEqual('关闭耳返', self.state()['text'])
        with patch.object(self.window.bridge, 'send') as send, patch.object(self.window, 'stop') as stop:
            self.window.toggle_ear_return()
            send.assert_called_once_with({'command': 'monitor', 'output_key': ''})
            stop.assert_not_called()
        self.window.on_worker({'event': 'monitor', 'state': 'disabled', 'output_key': ''})
        self.assertFalse(self.state()['active'])
        self.assertFalse(self.state()['pending'])
        self.assertTrue(self.window.running)
        self.assertEqual(model_id, self.window.selected.id)

    def test_idle_click_starts_selected_model_with_headphone_key(self):
        def begin():
            self.window.loading = True
            self.window.update_actions()
        self.window.start_button.setEnabled(True)
        with patch.object(self.window.natural_mode, 'preferred_monitor', return_value='phones'), \
                patch.object(self.window, 'toggle_start', side_effect=begin) as start:
            self.window.toggle_ear_return()
        start.assert_called_once()
        self.assertEqual('phones', self.window.settings.monitor_key)
        self.assertTrue(self.state()['pending'])
        self.assertFalse(self.state()['enabled'])

    def test_monitor_failure_does_not_stop_voice_and_can_retry(self):
        self.running()
        self.window.on_worker({'event': 'monitor', 'state': 'failed', 'message': 'output unplugged'})
        self.assertTrue(self.window.running)
        self.assertFalse(self.state()['active'])
        self.assertTrue(self.state()['enabled'])
        self.assertIn('耳机', self.state()['message'])

    def test_idle_clears_monitor_and_rejects_late_running_ack(self):
        self.running()
        self.window.on_worker({'event': 'monitor', 'state': 'running', 'output_key': 'phones'})
        self.window.on_worker({'event': 'state', 'state': 'idle'})
        self.window.on_worker({'event': 'monitor', 'state': 'running', 'output_key': 'phones'})
        self.assertFalse(self.state()['active'])
        self.assertFalse(self.state()['pending'])
        self.running()
        self.assertTrue(self.state()['enabled'])
        self.assertEqual('开启耳返', self.window.record_button.text())

    def test_double_click_does_not_queue_duplicate_monitor_commands(self):
        self.running()
        with patch.object(self.window.natural_mode, 'preferred_monitor', return_value='phones'), \
                patch.object(self.window.bridge, 'send') as send:
            self.window.toggle_ear_return()
            self.window.toggle_ear_return()
        send.assert_called_once()

    def test_failed_idle_start_does_not_leave_button_pending(self):
        self.window.start_button.setEnabled(True)
        with patch.object(self.window.natural_mode, 'preferred_monitor', return_value='phones'), \
                patch.object(self.window, 'toggle_start'):
            self.window.toggle_ear_return()
        self.assertFalse(self.state()['pending'])

    def test_startup_cancel_clears_pending_for_next_model(self):
        self.window.start_button.setEnabled(True)
        with patch.object(self.window.natural_mode, 'preferred_monitor', return_value='phones'), \
                patch.object(self.window, 'toggle_start', side_effect=lambda: setattr(self.window, 'loading', True)):
            self.window.toggle_ear_return()
        self.window.on_worker({'event': 'state', 'state': 'idle'})
        self.assertFalse(self.state()['pending'])
        self.running()
        self.assertTrue(self.state()['enabled'])

    def test_older_worker_never_receives_an_unsupported_dynamic_command(self):
        self.running()
        self.window.bridge.supports_dynamic_monitor = False
        with patch.object(self.window.bridge, 'send') as send:
            self.window.toggle_ear_return()
        send.assert_not_called()
        self.assertFalse(self.state()['enabled'])
        self.assertIn('停止', self.state()['message'])

    def test_startup_only_worker_uses_its_successful_running_state(self):
        self.window.bridge.supports_dynamic_monitor = False
        self.window.settings.monitor_key = 'phones'
        self.window.on_worker({'event': 'state', 'state': 'running', 'device': 'test', 'block_ms': 200})
        self.assertTrue(self.state()['active'])
        self.assertFalse(self.state()['enabled'])

    def test_bridge_negotiates_and_clears_monitor_capability(self):
        from PySide6.QtCore import QByteArray
        bridge = self.window.bridge
        with patch.object(bridge.process, 'readAllStandardOutput', return_value=QByteArray(b'{"event":"ready","supports_dynamic_monitor":true}\n')):
            bridge._stdout()
        self.assertTrue(getattr(bridge, 'supports_dynamic_monitor', False))
        with patch.object(bridge.process, 'readAllStandardOutput', return_value=QByteArray(b'{"event":"ready"}\n')):
            bridge._stdout()
        self.assertFalse(bridge.supports_dynamic_monitor)

    def test_failed_cleanup_waits_for_process_exit_before_next_model(self):
        from PySide6.QtCore import QByteArray, QProcess
        self.running()
        bridge = self.window.bridge
        packets = QByteArray(b'{"event":"state","state":"idle","cleanup_ok":false}\n'
                             b'{"event":"state","state":"idle","cleanup_ok":true}\n')
        with patch.object(bridge.process, 'readAllStandardOutput', return_value=packets), \
                patch.object(bridge.process, 'state', return_value=QProcess.Running), \
                patch.object(bridge.process, 'kill') as kill:
            bridge._stdout()
            kill.assert_called_once()
            self.assertEqual('stopping', bridge.state)
            self.assertTrue(self.window.stopping)
            self.assertFalse(self.window.device_scenes._idle())
            self.assertFalse(self.state()['enabled'])
            bridge._finished(-1, QProcess.CrashExit)
            self.assertEqual('idle', bridge.state)
            self.assertFalse(self.window.stopping)
            self.assertFalse(self.state()['active'])


if __name__ == '__main__':
    unittest.main()
