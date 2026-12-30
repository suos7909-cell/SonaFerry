"""Drive a real local recording process substitute, never a real microphone."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))
from PySide6.QtWidgets import QApplication
from voice_studio.ui import MainWindow
from voice_studio.web_studio import StudioBridge

FIXTURE = """
import argparse,sys,time,json
sys.path[:0]=[SRC,TEST]
from voice_studio.speaker_profile import SpeakerProfile
from voice_studio.speaker_focus import serialize
from test_speaker_focus import features
p=argparse.ArgumentParser()
p.add_argument('--directory')
p.add_argument('--input-key')
a=p.parse_args()
print(json.dumps(dict(event='progress',phase='capturing',progress=22,level=52)),flush=True)
if a.input_key=='pending':
    time.sleep(15)
if a.input_key=='failure':
    print(json.dumps(dict(event='error', message='not enough voice')),flush=True)
    sys.exit(1)
if a.input_key!='empty':
    SpeakerProfile(a.directory).store(serialize(features()) if a.input_key!='invalid' else b'invalid')
if a.input_key!='incomplete':
    print(json.dumps(dict(event='completed')),flush=True)
"""


@unittest.skipUnless(os.name=='nt', 'Windows user profile')
class SpeakerUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, VOICE_STUDIO_USER_DATA=self.temp.name)
        self.env.start()
        self.w = MainWindow(auto_probe=False)
        self.w.startup_timer.stop()
        self.w.license_timer.stop()
        self.w.natural_mode.choose('library')
        self.web = StudioBridge(self.w)
        self.web.ready = True
        self.c = self.w.speaker_focus
        self.c.script = Path(self.temp.name)/'fixture.py'
        test = Path(__file__).resolve().parent
        self.c.script.write_text(FIXTURE.replace('SRC',repr(str(test.parent/'src')))
            .replace('TEST',repr(str(test))),encoding='utf-8')
        self.c.python = Path(sys.executable)
        self.installed = patch('voice_studio.speaker_assets.available',return_value=True)
        self.installed.start()
        self.device = patch.object(self.c,'microphone',return_value={'key':'ok','name':'Mic'})
        self.mic = self.device.start()

    def tearDown(self):
        self.device.stop()
        self.installed.stop()
        self.w.running=self.w.stopping=self.w.loading=self.w.probing=self.w.route_checking=False
        self.w.close()
        self.w.deleteLater()
        self.app.processEvents()
        self.env.stop()
        self.temp.cleanup()

    def wait(self,condition):
        until = time.monotonic()+8
        while not condition() and time.monotonic()<until:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(condition(),self.c.snapshot())

    def action(self,operation):
        self.web._dispatch({'action':'speaker_focus','value':operation})

    def test_success_enable_disable_delete_without_denoise_preference_loss(self):
        c = self.c
        was = self.w.input_noise.isChecked()
        self.assertFalse(c.requested())
        self.action('enroll')
        self.wait(lambda:not c.busy)
        self.assertTrue(c.requested(), c.snapshot())
        self.assertTrue(self.web.snapshot()['speaker_focus']['enabled'])
        self.assertFalse(self.w.input_noise.isEnabled())
        self.assertTrue(c.profile.present())
        self.action('disable')
        self.assertFalse(c.requested())
        self.assertTrue(self.w.input_noise.isEnabled())
        self.assertEqual(was,self.w.input_noise.isChecked())
        self.action('enable')
        self.assertTrue(c.requested())
        self.action('delete')
        self.assertFalse(c.profile.present())
        self.assertFalse(self.web.snapshot()['speaker_focus']['registered'])

    def test_activity_only_reflects_current_session_and_allowed_states(self):
        self.c.profile.store(b'fixture')
        self.c._refresh()
        self.w.last_audio_health = dict(speaker_focus=dict(enabled=True, activity='passed', score=.7))
        self.assertIsNone(self.c.snapshot()['activity'])
        self.w.running = True
        self.assertEqual(self.c.snapshot()['activity'], 'passed')
        self.assertNotIn('score', self.c.snapshot())
        self.w.last_audio_health['speaker_focus']['activity'] = 'invalid'
        self.assertIsNone(self.c.snapshot()['activity'])
        self.w.running = False

    def test_old_profile_survives_cancel_incomplete_error_and_malformed_result(self):
        self.c.profile.store(b'old')
        prior = self.c.profile.path.read_bytes()
        for scenario in ['pending','empty','failure','invalid','incomplete']:
            self.mic.return_value={'key':scenario,'name':'Mic'}
            self.action('enroll')
            self.assertTrue(self.c.busy)
            with self.assertRaises(ValueError):
                self.web._dispatch({'action':'check','key':'tail','value':True})
            with self.assertRaises(ValueError):
                self.c.requested()
            with patch.object(self.w,'stop_preview') as preview:
                self.w.toggle_start()
                self.w.toggle_ear_return()
                preview.assert_not_called()
            if scenario=='pending':
                self.wait(lambda:self.c.snapshot()['level']==52)
                self.action('cancel')
            self.wait(lambda:not self.c.busy)
            self.assertEqual(prior,self.c.profile.path.read_bytes())
            self.assertFalse(list(Path(self.temp.name).glob('.enroll-*')))
            self.assertIn(self.c.snapshot()['phase'],('error','cancelled'))

    def test_filter_can_switch_during_live_library_and_natural_output_without_stopping(self):
        self.c.profile.store(b'fixture')
        self.c._refresh()
        self.assertEqual(self.c.snapshot()['mode'], 'continuous')
        self.w.running = True
        with patch.object(self.w.bridge, 'send') as send, patch.object(self.w, 'stop') as stop:
            self.action('strict')
            send.assert_called_once_with(dict(command='speaker_mode', mode='strict'))
            self.assertEqual(self.c.profile.mode(), 'strict')
            with patch.object(self.w.natural_mode, 'bridge') as bridge:
                bridge.active = True
                bridge.set_speaker_mode.return_value = True
                self.action('continuous')
                bridge.set_speaker_mode.assert_called_once_with('continuous')
                self.assertEqual(self.c.snapshot()['mode'], 'continuous')
                bridge.set_speaker_mode.return_value = False
                with self.assertRaises(ValueError):
                    self.action('strict')
                self.assertEqual(self.c.profile.mode(), 'continuous')
            stop.assert_not_called()
        self.w.stopping = True
        with self.assertRaises(ValueError):
            self.action('strict')

    def test_locked_and_bad_actions_are_rejected(self):
        for bad in (None, {}, 'start', True):
            with self.assertRaises(ValueError):
                self.action(bad)
        self.w.running=True
        for op in ('enroll','enable','disable','delete'):
            with self.assertRaises(ValueError):
                self.action(op)
        self.w.running=False
        self.mic.return_value=None
        with self.assertRaises(ValueError):
            self.action('enroll')

    def queue_reenroll(self):
        self.w.running = True
        self.assertFalse(self.c.snapshot()['can_enroll'])
        self.assertTrue(self.c.snapshot()['can_stop_enroll'])
        with patch.object(self.w.bridge, 'stop') as stop:
            self.action('stop_enroll')
            stop.assert_called_once()
        self.assertTrue(self.w.stopping)
        self.assertTrue(self.c.busy)
        self.assertEqual(self.c.phase, 'releasing')
        self.assertIsNone(self.c.stage)
        with self.assertRaises(ValueError):
            self.action('stop_enroll')

    def test_stop_and_reenroll_waits_for_release_then_replaces_only_on_success(self):
        self.c.profile.store(b'old')
        self.c._refresh()
        for cleanup in ('cleanup_ok', 'cleanup_complete'):
            old = self.c.profile.path.read_bytes()
            self.queue_reenroll()
            self.assertEqual(self.c.profile.path.read_bytes(), old)
            self.w.on_worker(dict(event='state', state='idle', **{cleanup: True}))
            self.wait(lambda: not self.c.busy)
            self.assertEqual(self.c.phase, 'success')
            self.assertNotEqual(self.c.profile.path.read_bytes(), old)
            self.assertTrue(self.c.requested())

    def test_no_delayed_capture_after_cancel_timeout_device_change_or_unclean_stop(self):
        self.c.profile.store(b'old')
        old = self.c.profile.path.read_bytes()
        for reason in ('cancel', 'timeout', 'changed', 'missing', 'failed'):
            self.mic.return_value = {'key':'ok','name':'Mic'}
            self.queue_reenroll()
            if reason == 'cancel':
                self.action('cancel')
            if reason == 'timeout':
                self.c.timer.timeout.emit()
            if reason == 'changed':
                self.mic.return_value = {'key':'other','name':'Mic'}
            cleanup = {} if reason == 'missing' else {'cleanup_ok': reason != 'failed'}
            with patch.object(self.c, '_begin') as begin:
                self.w.on_worker(dict(event='state', state='idle', **cleanup))
                self.app.processEvents()
                begin.assert_not_called()
            self.assertFalse(self.c.busy)
            self.assertTrue(self.c.snapshot()['can_enroll'])
            self.assertEqual(self.c.phase, 'cancelled' if reason == 'cancel' else 'error')
            self.assertEqual(self.c.profile.path.read_bytes(), old)

    def test_retry_directly_after_bad_take(self):
        self.mic.return_value = {'key': 'failure', 'name': 'Mic'}
        self.action('enroll')
        self.wait(lambda: not self.c.busy)
        self.assertEqual(self.c.phase, 'error')
        self.assertTrue(self.c.snapshot()['can_enroll'])
        self.mic.return_value = {'key': 'ok', 'name': 'Mic'}
        self.action('enroll')
        self.wait(lambda: not self.c.busy)
        self.assertEqual(self.c.phase, 'success')

    def test_dialect_enrollment_reuses_stop_confirmation_and_keeps_mandarin(self):
        c = self.c
        self.action('enroll')
        self.wait(lambda: not c.busy)
        first = c.profile.read_active()
        self.assertEqual(c.snapshot()['readings'], ['standard'])
        self.w.running = True
        with patch.object(self.w.bridge, 'stop') as stop:
            self.action('stop_enroll_dialect')
            stop.assert_called_once()
        self.assertEqual(c.snapshot()['slot'], 'dialect')
        with self.assertRaises(ValueError):
            self.action('enroll')
        self.w.on_worker(dict(event='state',state='idle',cleanup_ok=True))
        self.wait(lambda: not c.busy)
        self.assertEqual(c.phase, 'success')
        self.assertEqual(c.snapshot()['readings'], ['standard','dialect'])
        self.assertEqual(c.profile.samples()['standard'],first)
        prior = c.profile.path.read_bytes()
        self.mic.return_value={'key':'failure','name':'Mic'}
        self.action('enroll_dialect')
        self.wait(lambda: not c.busy)
        self.assertEqual(c.phase, 'error')
        self.assertEqual(c.profile.path.read_bytes(),prior)
        self.action('delete_dialect')
        self.assertEqual(c.profile.read_active(),first)
        self.assertTrue(c.requested())
        self.assertEqual(c.snapshot()['readings'], ['standard'])

    def test_dialect_alone_and_delete_last_reading(self):
        self.action('enroll_dialect')
        self.wait(lambda: not self.c.busy)
        self.assertEqual(self.c.snapshot()['readings'], ['dialect'])
        self.assertTrue(self.c.requested())
        self.action('delete_dialect')
        self.assertFalse(self.c.requested())
        self.assertEqual(self.c.snapshot()['readings'], [])

    def test_missing_component_or_damaged_file_cannot_disable_a_requested_filter(self):
        self.c.profile.store(b'test')
        with patch('voice_studio.speaker_assets.available',return_value=False):
            with self.assertRaises(ValueError):
                self.c.requested()
        self.c.profile.path.write_bytes(b'invalid')
        self.assertTrue(self.c.snapshot()['registered'])
        with self.assertRaises(ValueError):
            self.c.requested()
        self.action('delete')
        self.assertFalse(self.c.requested())
