"""Legacy setup stays opt-in and keeps recovery until every phase persists."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from PySide6.QtWidgets import QApplication, QComboBox, QWidget
from voice_studio.audio_setup_ui import AudioSetupDialog
from voice_studio.domain import AudioSettings, SettingsStore, atomic_json
from voice_studio.routing import RoutePlan

APP = QApplication.instance() or QApplication([])


class MemoryWindow(QWidget):
    def __init__(self, root, mode):
        super().__init__()
        self.settings = AudioSettings(route_mode=mode, input_key='scene-input')
        self.store = SettingsStore(root)
        self.store.save(self.settings)
        self.running = self.loading = self.probing = False
        self.requires_independent_feed = False
        self.audio_sink = None
        self.hostapi = QComboBox(self)
        self.hostapi.addItem('Windows WASAPI')
        self.notices, self.errors = [], []

    def populate_devices(self):
        pass

    def show_notice(self, message):
        self.notices.append(message)

    def show_error(self, message):
        self.errors.append(message)


class MemoryController:
    def __init__(self, window, root):
        self.window, self.root = window, root
        self.default_writes = 0
        self.completed = False
        self.path = root / 'audio-route-backup.json'
        self.original = dict(input_key='before-input', output_key='before-output',
                             monitor_key='before-monitor', hostapi='Windows WASAPI',
                             route_mode=window.settings.route_mode, audio_sink=None)

    def reconfigure(self, plan, saved, change_defaults=True):
        self.default_writes += 6 if change_defaults else 0

    def restore(self, *, finalize=True):
        if finalize:
            self.path.unlink()
        else:
            atomic_json(self.path, dict(route_restore_phase='route_restored'))
        return dict(self.original)

    def complete_restore(self):
        saved = self.window.store.load()
        if saved.input_key != self.original['input_key']:
            raise AssertionError('Application preferences must persist before recovery cleanup')
        self.completed = True
        self.path.unlink()


class AudioSetupDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='voxmod-setup-safe-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for target in ('replan', 'check_attestation_driver'):
            mocking = patch.object(AudioSetupDialog, target, return_value=None)
            mocking.start()
            self.addCleanup(mocking.stop)
        mocking = patch('voice_studio.audio_setup_ui.user_root', return_value=self.root)
        mocking.start()
        self.addCleanup(mocking.stop)
        self.windows, self.dialogs = [], []

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.close()
        for window in self.windows:
            window.close()

    def dialog(self, mode='independent'):
        window = MemoryWindow(self.root, mode)
        dialog = AudioSetupDialog(window)
        controller = MemoryController(window, self.root)
        dialog.controller = controller
        dialog.plan = RoutePlan('chosen-input', 'chosen-output', 'Microphone', 'Feed',
                                'capture', 'Virtual microphone', 'playback', 'Headphones', mode)
        dialog.vm_ready = True
        self.windows.append(window)
        self.dialogs.append(dialog)
        return window, dialog, controller

    def test_every_mode_exposes_unchecked_default_switch_and_does_not_write_defaults(self):
        for mode in ('independent', 'dubbing_compat', 'voicemeeter', 'cable'):
            with self.subTest(mode=mode):
                window, dialog, controller = self.dialog(mode)
                self.assertFalse(dialog.set_defaults.isChecked())
                self.assertFalse(dialog.set_defaults.isHidden())
                dialog.apply()
                self.assertEqual([], window.errors)
                self.assertEqual(0, controller.default_writes)

    def test_explicit_checked_option_is_the_only_default_mutation_trigger(self):
        for mode in ('independent', 'dubbing_compat', 'voicemeeter', 'cable'):
            with self.subTest(mode=mode):
                window, dialog, controller = self.dialog(mode)
                dialog.set_defaults.setChecked(True)
                dialog.apply()
                self.assertEqual([], window.errors)
                self.assertEqual(6, controller.default_writes)

    def test_restore_persists_application_settings_before_removing_backup(self):
        window, dialog, controller = self.dialog()
        atomic_json(controller.path, dict(original=True))
        with patch.object(dialog, 'restore_driver_endpoint_visibility', return_value=dict(status='ready')):
            dialog.restore()
        self.assertEqual([], window.errors)
        self.assertEqual('before-input', window.store.load().input_key)
        self.assertTrue(controller.completed)
        self.assertFalse(controller.path.exists())

    def test_failed_visibility_keeps_route_recovery_available(self):
        window, dialog, controller = self.dialog()
        atomic_json(controller.path, dict(original=True))
        with patch.object(dialog, 'restore_driver_endpoint_visibility', return_value=dict(status='blocked', message='visibility failure')):
            dialog.restore()
        self.assertTrue(window.errors)
        self.assertFalse(controller.completed)
        self.assertTrue(controller.path.exists())

    def test_failed_preferences_save_keeps_route_recovery_available(self):
        window, dialog, controller = self.dialog()
        atomic_json(controller.path, dict(original=True))
        with patch.object(window.store, 'save', side_effect=OSError('disk failure')), \
                patch.object(dialog, 'restore_driver_endpoint_visibility', return_value=dict(status='ready')):
            dialog.restore()
        self.assertTrue(window.errors)
        self.assertFalse(controller.completed)
        self.assertTrue(controller.path.exists())


if __name__ == '__main__':
    unittest.main()
