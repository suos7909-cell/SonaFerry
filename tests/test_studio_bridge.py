"""Controller/bridge regressions without audio capture or a WebEngine renderer."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from dataclasses import replace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication
from voice_studio.ui import MainWindow
from voice_studio.web_studio import StudioBridge


class PreviewPlayer(QObject):
    started = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plays = []
        self.stops = 0
        self.player = SimpleNamespace(position=lambda: 1250, duration=lambda: 4500)

    def play(self, path, output_id):
        self.plays.append((Path(path), output_id))
        self.started.emit('Test headphones')

    def stop(self):
        self.stops += 1


class StudioBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.environ = patch.dict(os.environ, {'VOICE_STUDIO_USER_DATA': self.temp.name})
        self.environ.start()
        self.window = MainWindow(auto_probe=False)
        self.window.natural_mode.choose('library')
        self.window.startup_timer.stop()
        self.window.license_timer.stop()
        self.bridge = StudioBridge(self.window)
        self.bridge.ready = True
        # Generate local WAV fixtures without publishing any recorded voices.
        import wave
        import shutil
        fixture = Path(self.temp.name) / 'fixture'
        data = fixture / 'data'
        (data / 'previews').mkdir(parents=True)
        source = Path(__file__).resolve().parents[1] / 'data'
        shutil.copyfile(source / 'voice-metadata.json', data / 'voice-metadata.json')
        for i in range(2):
            name = f'fixture-{i}.wav'
            with wave.open(str(data / 'previews' / name), 'wb') as wav:
                wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                wav.writeframes(bytes(32000))
            self.window.models[i] = replace(self.window.models[i], preview=name)
        for mod in ('ui', 'voice_metadata', 'web_studio'):
            self.enterContext(patch('voice_studio.' + mod + '.app_root', return_value=fixture))
        self.sample = self.window.models[0]

    def tearDown(self):
        self.window.running = self.window.loading = self.window.stopping = False
        self.window.probing = self.window.route_checking = False
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        self.environ.stop()
        self.temp.cleanup()

    def prepare_preview(self):
        self.window.preview_output.addItem('Test headphones', 'test-headphones')
        self.window.preview_output.setCurrentIndex(1)
        factory = patch('voice_studio.preview_audio.AudioPreview', PreviewPlayer)
        factory.start()
        self.addCleanup(factory.stop)

    def test_preview_without_physical_outputs_reports_an_actionable_failure(self):
        with patch('voice_studio.preview_audio.available_outputs', return_value=[]):
            self.bridge.dispatch(json.dumps({'action': 'preview', 'id': self.sample.id}))
        state = self.bridge.snapshot()['preview_state']
        self.assertEqual(state['phase'], 'failed')
        self.assertIsNone(state['id'])
        self.assertIn('耳机', state['error'])

    def test_catalogue_publishes_search_fields_and_real_preview_availability(self):
        rows = {v['id']: v for v in self.bridge.snapshot()['voices']}
        original = self.sample
        self.assertIn('aliases', rows[original.id])
        self.assertTrue(set(original.aliases).issubset(rows[original.id]['aliases']))
        self.assertIn('category', rows[original.id])
        self.assertEqual(original.gender, rows[original.id]['gender'])
        self.assertTrue(rows[self.sample.id]['preview_available'])
        self.window.models = [replace(self.sample, preview='missing-audition.wav')]
        self.assertFalse(self.bridge.snapshot()['voices'][0]['preview_available'])

    def test_stopping_is_active_and_explained_even_after_running_clears(self):
        self.window.stopping = True
        self.window.update_actions()
        run = self.bridge.snapshot()['run']
        self.assertTrue(run['active'])
        self.assertEqual('stopping', run['phase'])
        self.assertTrue(run['reason'])
        self.assertFalse(run['enabled'])

    def test_readiness_reports_missing_runtime_and_public_models(self):
        self.window.registry.components = []
        self.window.registry.assets = Path(self.temp.name) / 'absent-assets'
        state = self.bridge.snapshot()
        self.assertIn('readiness', state)
        ready = state['readiness']
        self.assertTrue(ready['model']['ready'])
        for key in ('input', 'output', 'runtime', 'resources'):
            self.assertFalse(ready[key]['ready'], key)
            self.assertTrue(ready[key]['reason'], key)
        self.assertTrue(ready['resources']['missing'])
        self.assertTrue(state['run']['reason'])

    def test_running_keeps_stop_enabled(self):
        self.window.running = True
        self.window.update_actions()
        run = self.bridge.snapshot()['run']
        self.assertTrue(run['active'])
        self.assertTrue(run['enabled'])
        self.assertEqual('running', run['phase'])

    def test_scene_action_reaches_controller_and_transaction_blocks_start(self):
        request = {'action': 'audio_scene', 'operation': 'refresh'}
        with patch.object(self.window.device_scenes, 'dispatch') as dispatch:
            self.bridge.dispatch(json.dumps(request))
        dispatch.assert_called_once_with(request)
        self.window.device_scenes.state['busy'] = True
        self.window.update_actions()
        self.assertFalse(self.window.start_button.isEnabled())
        self.assertTrue(self.bridge.snapshot()['run']['active'])
        with patch.object(self.window.bridge, 'request') as worker:
            self.window.start_voice()
        worker.assert_not_called()

    def test_release_build_exposes_feed_destination_separately_from_listening_device(self):
        w = self.window
        w.settings.route_mode = 'independent'
        self.assertFalse(w.requires_independent_feed)
        self.assertIs(self.bridge.combo_widget('output'), w.output_route)
        self.assertIs(self.bridge.combo_widget('local_output'), w.output)
        receiver = {'id': 'verified-feed', 'name': 'Virtual microphone'}
        w.audio_sink = {'kind': 'native-feed'}
        with patch.object(w, 'selected_feed_capture', return_value=receiver):
            self.assertEqual(self.bridge.selected_receiver(), receiver)

    def test_pending_parameter_commit_cannot_overwrite_device_transaction(self):
        self.window.device_scenes.state['busy'] = True
        with patch.object(self.window.store, 'save') as save:
            self.window.commit_parameters()
        save.assert_not_called()

    def test_verified_source_runtime_can_start_with_the_noise_rack(self):
        w = self.window
        self.assertIsNotNone(w.noise_rack_panel)
        component = SimpleNamespace(id='cpu', source_development=True, packaged_test_worker=False)
        with patch.object(w, 'runtime_resources_required', return_value=False), \
                patch.object(w, 'selected_audio_device', return_value={'id': 'physical-input'}), \
                patch.object(w, 'feed_route_ready', return_value=True), \
                patch.object(w, 'selectable_input', return_value=True), \
                patch.object(w, 'collect_settings'), \
                patch.object(w.registry, 'select', return_value=component), \
                patch.object(w.bridge, 'request') as request:
            w.start_voice()
        self.assertEqual(w.last_run_error, '')
        self.assertTrue(w.loading)
        self.assertEqual(request.call_args.args[1]['command'], 'start')
        self.assertIn('noise_rack', request.call_args.args[1])

    def test_voice_direction_selects_a_matching_model_and_pitch_preserving_devices(self):
        w = self.window
        w.settings.input_key, w.settings.output_key, w.settings.monitor_key = 'mic', 'feed', 'phones'
        before = (w.settings.input_key, w.settings.output_key, w.settings.monitor_key,
                  w.settings.component, w.settings.block_time, w.settings.extra_time)
        ids = ('rvc_1e06a35d8669464f72e4', 'free_male')
        w.models = [replace(m, weights=__file__) if m.id in ids else m for m in w.models]
        for value, model_id, pitch in [('male_to_female', 'rvc_1e06a35d8669464f72e4', 12),
                                      ('female_to_male', 'free_male', -12)]:
            self.bridge._dispatch({'action': 'voice_direction', 'value': value})
            self.assertEqual(w.selected.id, model_id)
            self.assertEqual(w.settings.model_id, model_id)
            self.assertEqual(w.pitch.value(), pitch)
            self.assertEqual(w.store.load().pitch, pitch)
            self.assertEqual(before, (w.settings.input_key, w.settings.output_key, w.settings.monitor_key,
                                     w.settings.component, w.settings.block_time, w.settings.extra_time))
        self.bridge._dispatch({'action': 'voice_direction', 'value': 'original_pitch'})
        self.assertEqual(w.pitch.value(), 0)
        self.assertEqual(w.selected.id, 'free_male')

    def test_public_starter_voices_support_both_directions(self):
        w = self.window
        w.models = [replace(m, weights=__file__) for m in w.models
                    if m.id in ('rvc_0b26f0d3050200b28f36', 'rvc_ff9290ae9a9674d23459')]
        for direction, name, pitch in [('male_to_female', 'Bunga', 10), ('female_to_male', 'Ariff', -10)]:
            self.bridge._dispatch({'action': 'voice_direction', 'value': direction})
            self.assertEqual((w.selected.name, w.pitch.value()), (name, pitch))

    def test_voice_direction_cannot_change_a_busy_engine_or_choose_an_unavailable_model(self):
        w = self.window
        before = w.selected.id, w.pitch.value()
        w.loading = True
        with self.assertRaisesRegex(ValueError, '停止'):
            self.bridge._dispatch({'action': 'voice_direction', 'value': 'male_to_female'})
        w.loading = False
        w.models = [m for m in w.models if m.id not in ('rvc_1e06a35d8669464f72e4', 'rvc_0b26f0d3050200b28f36')]
        with self.assertRaisesRegex(ValueError, '音色'):
            self.bridge._dispatch({'action': 'voice_direction', 'value': 'male_to_female'})
        self.assertEqual(before, (w.selected.id, w.pitch.value()))

    def test_workstation_quality_preserves_the_selected_voice_pitch_and_audio_route(self):
        w = self.window
        w.pitch.set_value(-7)
        w.settings.input_key, w.settings.output_key, w.settings.monitor_key = 'mic', 'feed', 'phones'
        before = w.selected.id, w.pitch.value(), w.settings.input_key, w.settings.output_key, w.settings.monitor_key
        with patch.object(w.registry, 'select', return_value=SimpleNamespace(id='cuda13')):
            self.bridge._dispatch({'action': 'workstation_quality'})
        self.assertEqual(before, (w.selected.id, w.pitch.value(), w.settings.input_key,
                                  w.settings.output_key, w.settings.monitor_key))
        saved = w.store.load()
        self.assertEqual((saved.component, saved.inference_precision, saved.extra_time),
                         ('cuda13', 'float32', 1.5))
        self.assertEqual(w.content_context.currentData(), 1.5)
        self.assertEqual(w.component_choice.currentData(), 'cuda13')

    def test_workstation_quality_save_failure_keeps_the_previous_controls_and_settings(self):
        w = self.window
        before = w.settings, w.content_context.currentData(), w.component_choice.currentData()
        with patch.object(w.registry, 'select', return_value=SimpleNamespace(id='cuda13')), \
                patch.object(w.store, 'save', side_effect=OSError('Disk unavailable')):
            with self.assertRaises(OSError):
                self.bridge._dispatch({'action': 'workstation_quality'})
        self.assertIs(w.settings, before[0])
        self.assertEqual((w.content_context.currentData(), w.component_choice.currentData()), before[1:])

    def test_preview_tracks_actual_id_progress_and_toggles_same_voice(self):
        self.prepare_preview()
        self.bridge._dispatch({'action': 'preview', 'id': self.sample.id})
        player = self.window._preview_player
        state = self.bridge.snapshot()['preview_state']
        self.assertEqual(self.sample.id, state['id'])
        self.assertEqual('playing', state['phase'])
        self.assertAlmostEqual(1.25, state['position'])
        self.assertAlmostEqual(4.5, state['duration'])
        self.bridge._dispatch({'action': 'preview', 'id': self.sample.id})
        self.assertEqual(1, len(player.plays))
        self.assertFalse(self.window.preview_playing)
        self.assertIsNone(self.bridge.snapshot()['preview_state']['id'])

    def test_preview_switch_finish_and_failure_do_not_leave_stale_id(self):
        self.prepare_preview()
        samples = [m for m in self.window.models if m.preview][:2]
        for model in samples:
            self.bridge._dispatch({'action': 'preview', 'id': model.id})
        player = self.window._preview_player
        self.assertEqual(2, len(player.plays))
        self.assertEqual(samples[-1].id, self.bridge.snapshot()['preview_state']['id'])
        player.finished.emit()
        self.assertIsNone(self.bridge.snapshot()['preview_state']['id'])
        self.assertEqual('ended', self.bridge.snapshot()['preview_state']['phase'])
        self.bridge._dispatch({'action': 'preview', 'id': samples[0].id})
        player.failed.emit('Output disconnected')
        state = self.bridge.snapshot()['preview_state']
        self.assertIsNone(state['id'])
        self.assertEqual('failed', state['phase'])
        self.assertEqual('Output disconnected', state['error'])
        self.assertFalse(self.window.preview_playing)

    def test_cancel_during_preview_preparation_clears_pending_status(self):
        self.prepare_preview()
        with patch.object(PreviewPlayer, 'play', return_value=None):
            self.bridge._dispatch({'action': 'preview', 'id': self.sample.id})
        state = self.bridge.snapshot()['preview_state']
        self.assertEqual('preparing', state['phase'])
        self.assertEqual(self.sample.id, state['id'])
        self.bridge._dispatch({'action': 'stop_preview'})
        self.assertIsNone(self.bridge.snapshot()['preview_state']['id'])
        self.assertFalse(self.window.model_status.text().startswith('正在准备试听'))

    def test_corrupt_preview_file_is_not_advertised_as_available(self):
        root = Path(self.temp.name)
        preview = root / 'data/previews/broken.wav'
        preview.parent.mkdir(parents=True)
        preview.write_bytes(b'Not a decodable WAV file')
        self.window.models = [replace(self.sample, preview=preview.name)]
        with patch('voice_studio.web_studio.app_root', return_value=root), \
                patch('voice_studio.voice_metadata.app_root', return_value=root):
            self.assertFalse(self.bridge.snapshot()['voices'][0]['preview_available'])

    def test_actions_use_stable_ids_and_separate_setup_from_export(self):
        calls = []
        with patch.object(self.window, 'select_model', side_effect=lambda m: calls.append(m.id)), \
                patch.object(self.window, 'show_audio_setup', side_effect=lambda: calls.append('setup')), \
                patch.object(self.window, 'export_diagnostics', side_effect=lambda: calls.append('export')):
            self.bridge._dispatch({'action': 'use', 'id': self.sample.id})
            self.bridge._dispatch({'action': 'diagnostics'})
            self.bridge._dispatch({'action': 'export'})
        self.assertEqual([self.sample.id, 'setup', 'export'], calls)
        with self.assertRaisesRegex(ValueError, '音色目录已更新'):
            self.bridge._dispatch({'action': 'use', 'id': 'absent-id'})

    def test_named_local_actions_import_and_open_only_user_data_directory(self):
        with patch.object(self.window, 'import_model_folder') as importer, \
                patch('voice_studio.web_studio.QDesktopServices.openUrl', return_value=True) as opener:
            self.bridge._dispatch({'action': 'import_models'})
            importer.assert_called_once_with()
            self.bridge._dispatch({'action': 'open_data'})
            self.assertEqual(str(Path(self.temp.name).resolve()),
                             str(Path(opener.call_args.args[0].toLocalFile()).resolve()))

    def test_import_selects_same_model_in_persistent_runtime_settings(self):
        target = replace(self.sample, id='test_import', sha256=None, weights=None)
        payload = Path(self.temp.name) / 'test.pth'
        payload.write_bytes(b'An import flow fixture, never loaded as a model.')
        loaded = replace(target, weights=str(payload))
        with patch('voice_studio.ui.QFileDialog.getOpenFileName', return_value=(str(payload), '')), \
                patch('voice_studio.ui.read_catalog', return_value=[*self.window.models, loaded]):
            self.window.import_model_file(target)
        self.assertEqual(target.id, self.window.selected.id)
        self.assertEqual(target.id, self.window.settings.model_id)
        self.assertEqual(target.id, self.window.collect_settings().model_id)

    def test_import_selection_write_failure_keeps_previous_selection_and_reports_it(self):
        target = replace(self.sample, id='test_import', sha256=None, weights=None)
        payload = Path(self.temp.name) / 'test.pth'
        payload.write_bytes(b'A model selection fixture, never loaded.')
        previous = self.window.selected.id
        with patch('voice_studio.ui.QFileDialog.getOpenFileName', return_value=(str(payload), '')), \
                patch('voice_studio.ui.read_catalog', return_value=[*self.window.models, replace(target, weights=str(payload))]), \
                patch.object(self.window.store, 'save', side_effect=OSError('Disk full')), \
                patch.object(self.window, 'offer_support'):
            try:
                self.window.import_model_file(target)
            except OSError:
                self.fail('Import must report an unsaved selection without publishing success')
        self.assertEqual(previous, self.window.selected.id)
        self.assertEqual(previous, self.window.settings.model_id)
        self.assertIn('未保存', self.window.model_status.text())

    def test_engine_failure_is_published_as_recoverable_error(self):
        with patch.object(self.window, 'offer_support'):
            self.window.on_bridge_failed('Test worker failed')
        state = self.bridge.snapshot()['run']
        self.assertEqual('error', state['phase'])
        self.assertEqual('Test worker failed', state['reason'])
        self.assertFalse(state['active'])

    def test_failed_favorite_write_reports_error_without_changing_preference(self):
        notices = []
        self.bridge.notice.connect(notices.append)
        with patch('voice_studio.library_preferences.atomic_json', side_effect=OSError('Disk full')):
            self.bridge.dispatch(json.dumps({'action': 'favorite', 'id': self.sample.id, 'value': True}))
        self.assertFalse(self.window.library_preferences.favorite(self.sample.id))
        self.assertEqual(['Disk full'], notices)


if __name__ == '__main__':
    unittest.main()
