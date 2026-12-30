"""Restore ownership and durable retries using an in-memory Windows boundary."""
import copy
import inspect
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from voice_studio.domain import atomic_json
from voice_studio.routing import RouteController
from voice_studio import voxmod_driver_install as native


ORIGINAL_DEFAULTS = {
    '0:0': 'speakers-console', '0:1': 'speakers-media', '0:2': 'headphones-chat',
    '1:0': 'mic-console', '1:1': 'mic-media', '1:2': 'mic-chat',
}
TARGET = 'voxmod-capture'


class MemoryAudio:
    def __init__(self):
        self.current = dict(ORIGINAL_DEFAULTS)
        self.states = {identifier: {'flow': int(role[0]), 'state': 1}
                       for role, identifier in ORIGINAL_DEFAULTS.items()}
        self.states[TARGET] = {'flow': 1, 'state': 2}
        self.states['selected-playback'] = {'flow': 0, 'state': 1}
        self.writes = []
        self.fail_role = None
        self.ignore_visibility = False
        self.couple_console = False
        self.couple_bidirectional = False
        self.after_write = None

    def defaults(self):
        return dict(self.current)

    def endpoints(self, *, state_mask=1):
        return [dict(id=identifier, **state) for identifier, state in self.states.items()
                if state['state'] & state_mask]

    def set_default(self, endpoint, role):
        flow = self.states[endpoint]['flow']
        key = f'{flow}:{role}'
        if key == self.fail_role:
            raise OSError('default write failed')
        self.current[key] = endpoint
        if self.couple_bidirectional and role in (0, 1):
            self.current[f'{flow}:0'] = self.current[f'{flow}:1'] = endpoint
        elif self.couple_console and role == 0:
            self.current[f'{flow}:1'] = endpoint
        self.writes.append(('default', key, endpoint))
        if self.after_write:
            self.after_write(key, endpoint)

    def set_endpoint_visibility(self, endpoint, enabled):
        if not self.ignore_visibility:
            self.states[endpoint]['state'] = 1 if enabled else 2
        self.writes.append(('visibility', endpoint, enabled))


class DeferredRouteRestoreTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix='voxmod-restore-test-')
        self.addCleanup(self.folder.cleanup)
        self.audio = MemoryAudio()
        self.controller = RouteController(self.audio, Path(self.folder.name))
        self.saved_settings = {'input_key': 'original-input', 'output_key': 'original-output',
                               'monitor_key': 'original-monitor', 'hostapi': 'Windows WASAPI'}
        self.backup = dict(schema=2, defaults=dict(ORIGINAL_DEFAULTS), defaults_changed=True,
                           vm={}, plan=dict(capture_id=TARGET, playback_id='selected-playback'),
                           app_settings=dict(self.saved_settings))
        atomic_json(self.controller.path, self.backup)
        self.audio.current = {key: TARGET if key.startswith('1:') else 'selected-playback'
                              for key in ORIGINAL_DEFAULTS}
        self.audio.states[TARGET]['state'] = 1

    def deferred_restore(self):
        self.assertIn('finalize', inspect.signature(self.controller.restore).parameters,
                      'The dialog needs a durable restore that defers backup cleanup')
        return self.controller.restore(finalize=False)

    def test_backup_survives_until_app_preferences_and_visibility_are_committed(self):
        self.assertEqual(self.saved_settings, self.deferred_restore())
        self.assertEqual(ORIGINAL_DEFAULTS, self.audio.current)
        self.assertTrue(self.controller.path.is_file(), 'Later restore phases still need the original settings')
        persisted = json.loads(self.controller.path.read_text(encoding='utf-8'))
        self.assertEqual(self.saved_settings, persisted['app_settings'])
        self.assertTrue(callable(getattr(self.controller, 'complete_restore', None)))
        self.controller.complete_restore()
        self.assertFalse(self.controller.path.exists())

    def test_interrupted_later_phase_can_retry_from_a_new_controller(self):
        self.deferred_restore()
        reopened = RouteController(self.audio, Path(self.folder.name))
        restored = reopened.restore(finalize=False)
        self.assertEqual(self.saved_settings, restored)
        self.assertEqual(ORIGINAL_DEFAULTS, self.audio.current)
        self.assertTrue(reopened.path.exists())
        reopened.complete_restore()
        self.assertFalse(reopened.path.exists())

    def test_completion_cannot_discard_a_backup_before_route_restore(self):
        self.assertTrue(callable(getattr(self.controller, 'complete_restore', None)),
                        'Cleanup must be an explicit checked restore phase')
        with self.assertRaises(ValueError):
            self.controller.complete_restore()
        self.assertEqual(self.backup, json.loads(self.controller.path.read_text(encoding='utf-8')))

    def test_failure_to_record_restored_phase_keeps_original_backup_retryable(self):
        self.assertIn('finalize', inspect.signature(self.controller.restore).parameters)
        def fail_marker(path, value):
            if value.get('route_restore_phase') == 'route_restored':
                raise OSError('disk unavailable')
            atomic_json(path, value)
        with patch('voice_studio.routing.atomic_json', side_effect=fail_marker):
            with self.assertRaises(OSError):
                self.controller.restore(finalize=False)
        self.assertTrue(self.controller.path.exists())
        self.assertEqual(self.saved_settings, self.controller.read_backup()['app_settings'])
        self.assertEqual(self.saved_settings, self.controller.restore(finalize=False))

    def test_legacy_one_step_restore_still_restores_all_six_roles(self):
        self.assertEqual(self.saved_settings, self.controller.restore())
        self.assertEqual(ORIGINAL_DEFAULTS, self.audio.current)
        self.assertFalse(self.controller.path.exists())

    def test_console_multimedia_coupling_restores_distinct_original_roles(self):
        self.audio.couple_console = True
        self.assertEqual(self.saved_settings, self.deferred_restore())
        self.assertEqual(ORIGINAL_DEFAULTS, self.audio.current)

    def test_console_coupling_preserves_a_later_multimedia_choice(self):
        self.audio.couple_console = True
        self.audio.states['daily-speakers'] = {'flow': 0, 'state': 1}
        self.audio.current['0:1'] = 'daily-speakers'
        self.deferred_restore()
        self.assertEqual(dict(ORIGINAL_DEFAULTS, **{'0:1': 'daily-speakers'}), self.audio.current)

    def test_unreachable_bidirectionally_coupled_original_roles_retain_backup(self):
        self.audio.couple_bidirectional = True
        with self.assertRaisesRegex(ValueError, '恢复|角色|联动'):
            self.deferred_restore()
        self.assertTrue(self.controller.path.exists())
        self.assertLess(len(self.audio.writes), 40, 'An unreachable split must not loop indefinitely')

    def test_coupled_partial_write_failure_restarts_from_durable_owned_progress(self):
        self.audio.couple_console = True
        self.audio.fail_role = '0:1'
        with self.assertRaises(ValueError):
            self.deferred_restore()
        self.audio.fail_role = None
        reopened = RouteController(self.audio, Path(self.folder.name))
        reopened.restore(finalize=False)
        self.assertEqual(ORIGINAL_DEFAULTS, self.audio.current)

    def test_write_ahead_save_failure_never_changes_windows(self):
        with patch('voice_studio.routing.atomic_json', side_effect=OSError('journal full')):
            with self.assertRaises(ValueError):
                self.deferred_restore()
        self.assertEqual([], self.audio.writes)

    def test_third_endpoint_after_write_is_preserved_and_remains_unowned_on_retry(self):
        self.audio.states['daily-speakers'] = {'flow': 0, 'state': 1}
        def change(key, endpoint):
            self.audio.current['0:1'] = 'daily-speakers'
            self.audio.after_write = None
        self.audio.after_write = change
        with self.assertRaises(ValueError):
            self.deferred_restore()
        self.assertEqual('daily-speakers', self.audio.current['0:1'])
        self.deferred_restore()
        self.assertEqual(dict(ORIGINAL_DEFAULTS, **{'0:1': 'daily-speakers'}), self.audio.current)

    def test_process_exit_after_coupled_write_recovers_preserved_multimedia_choice(self):
        self.audio.couple_console = True
        self.audio.states['daily-speakers'] = {'flow': 0, 'state': 1}
        self.audio.current['0:1'] = 'daily-speakers'
        def interrupted(key, endpoint):
            raise SystemExit('process ended before readback')
        self.audio.after_write = interrupted
        with self.assertRaises(SystemExit):
            self.deferred_restore()
        self.audio.after_write = None
        reopened = RouteController(self.audio, Path(self.folder.name))
        reopened.restore(finalize=False)
        self.assertEqual(dict(ORIGINAL_DEFAULTS, **{'0:1': 'daily-speakers'}), self.audio.current)


class CaptureVisibilityRestoreTests(unittest.TestCase):
    def setUp(self):
        self.audio = MemoryAudio()
        self.before, _ = native._snapshot(self.audio)
        self.audio.states[TARGET]['state'] = 1
        self.identity = {'instance_id': 'own-driver-instance'}
        self.journal = dict(instance_id='own-driver-instance', endpoint_id=TARGET,
                            before=copy.deepcopy(self.before), phase='applied', after={})

        # Hardware/driver attestation is a separate boundary. Keep real snapshot,
        # role ownership, writes and readback logic under test without native COM.
        def context(audio, identity):
            snapshot, rows = native._snapshot(audio)
            row = next(row for row in rows if row['id'] == TARGET)
            return snapshot, row, rows
        self.boundary = patch.object(native, '_capture_context', side_effect=context)
        self.boundary.start()
        self.addCleanup(self.boundary.stop)

    def restore(self):
        return native._restore_capture(self.audio, self.identity, self.journal,
            persist=lambda value: setattr(self, 'persisted', json.loads(json.dumps(value))))

    def test_later_speaker_choice_and_unrelated_unplug_do_not_block_own_restore(self):
        self.audio.states['daily-speakers'] = {'flow': 0, 'state': 1}
        self.audio.current['0:1'] = 'daily-speakers'
        self.audio.states['headphones-chat']['state'] = 4
        try:
            result = self.restore()
        except native.DriverInstallError as error:
            self.fail('A later speaker choice must be retained, not block own endpoint restore: ' + str(error))
        self.assertEqual('daily-speakers', result['defaults']['0:1'])
        self.assertEqual(4, result['endpoints']['headphones-chat']['state'])
        self.assertEqual(2, result['endpoints'][TARGET]['state'])
        self.assertEqual([('visibility', TARGET, False)], self.audio.writes)

    def test_only_defaults_still_pointing_to_own_capture_are_restored(self):
        self.audio.states['new-mic'] = {'flow': 1, 'state': 1}
        self.audio.current.update({'1:0': TARGET, '1:1': 'new-mic', '1:2': TARGET})
        try:
            result = self.restore()
        except native.DriverInstallError as error:
            self.fail('Owned defaults can be restored without replacing a later microphone: ' + str(error))
        self.assertEqual({'1:0': 'mic-console', '1:1': 'new-mic', '1:2': 'mic-chat'},
                         {key: result['defaults'][key] for key in ('1:0', '1:1', '1:2')})
        self.assertEqual(2, result['endpoints'][TARGET]['state'])

    def test_missing_original_default_requires_a_choice_before_disabling_capture(self):
        self.audio.current['1:0'] = TARGET
        self.audio.states['mic-console']['state'] = 4
        with self.assertRaises(native.DriverInstallError):
            self.restore()
        self.assertEqual(1, self.audio.states[TARGET]['state'])
        self.assertEqual([], self.audio.writes)

    def test_partial_default_write_failure_can_retry_without_losing_user_choices(self):
        self.audio.current.update({'1:0': TARGET, '1:1': TARGET})
        self.audio.fail_role = '1:1'
        with self.assertRaises((native.DriverInstallError, OSError)):
            self.restore()
        self.audio.fail_role = None
        try:
            result = self.restore()
        except native.DriverInstallError as error:
            self.fail('A restore interrupted after an individual role write must be retryable: ' + str(error))
        self.assertEqual('mic-console', result['defaults']['1:0'])
        self.assertEqual('mic-media', result['defaults']['1:1'])
        self.assertEqual(2, result['endpoints'][TARGET]['state'])

    def test_driver_instance_change_is_still_rejected_before_any_write(self):
        self.identity['instance_id'] = 'another-driver-instance'
        with self.assertRaises(native.DriverInstallError):
            self.restore()
        self.assertEqual([], self.audio.writes)

    def test_visibility_requires_readback_before_reporting_restored(self):
        self.audio.ignore_visibility = True
        with self.assertRaises(native.DriverInstallError):
            self.restore()
        self.assertEqual(1, self.audio.states[TARGET]['state'])

    def test_console_multimedia_coupling_restores_distinct_original_capture_roles(self):
        self.audio.couple_console = True
        self.audio.current.update({key: TARGET for key in ('1:0', '1:1', '1:2')})
        result = self.restore()
        self.assertEqual(ORIGINAL_DEFAULTS, result['defaults'])
        self.assertEqual(2, result['endpoints'][TARGET]['state'])

    def test_console_coupling_does_not_replace_a_later_multimedia_microphone(self):
        self.audio.couple_console = True
        self.audio.states['new-mic'] = {'flow': 1, 'state': 1}
        self.audio.current.update({'1:0': TARGET, '1:1': 'new-mic', '1:2': TARGET})
        result = self.restore()
        self.assertEqual(dict(ORIGINAL_DEFAULTS, **{'1:1': 'new-mic'}), result['defaults'])
        self.assertEqual(2, result['endpoints'][TARGET]['state'])

    def test_unreachable_coupled_capture_roles_do_not_disable_or_claim_complete(self):
        self.audio.couple_bidirectional = True
        self.audio.current.update({key: TARGET for key in ('1:0', '1:1', '1:2')})
        with self.assertRaises((native.DriverInstallError, ValueError)):
            self.restore()
        self.assertEqual(1, self.audio.states[TARGET]['state'])
        self.assertLess(len(self.audio.writes), 40, 'An unreachable split must remain retryable')

    def test_coupled_capture_write_failure_restarts_from_saved_progress(self):
        self.audio.couple_console = True
        self.audio.current.update({key: TARGET for key in ('1:0', '1:1', '1:2')})
        self.audio.fail_role = '1:1'
        with self.assertRaises(native.DriverInstallError):
            self.restore()
        self.audio.fail_role = None
        self.journal = json.loads(json.dumps(self.persisted))
        result = self.restore()
        self.assertEqual(ORIGINAL_DEFAULTS, result['defaults'])
        self.assertEqual(2, result['endpoints'][TARGET]['state'])

    def test_capture_write_ahead_failure_keeps_visibility_and_defaults_untouched(self):
        self.audio.current['1:0'] = TARGET
        with self.assertRaises(native.DriverInstallError):
            native._restore_capture(self.audio, self.identity, self.journal,
                                    persist=lambda value: (_ for _ in ()).throw(OSError('journal full')))
        self.assertEqual([], self.audio.writes)
        self.assertEqual(1, self.audio.states[TARGET]['state'])

    def test_process_exit_after_capture_coupling_recovers_preserved_microphone(self):
        self.audio.couple_console = True
        self.audio.states['new-mic'] = {'flow': 1, 'state': 1}
        self.audio.current.update({'1:0': TARGET, '1:1': 'new-mic', '1:2': TARGET})
        def interrupted(key, endpoint):
            raise SystemExit('process ended before readback')
        self.audio.after_write = interrupted
        with self.assertRaises(SystemExit):
            self.restore()
        self.audio.after_write = None
        self.journal = json.loads(json.dumps(self.persisted))
        result = self.restore()
        self.assertEqual(dict(ORIGINAL_DEFAULTS, **{'1:1': 'new-mic'}), result['defaults'])
        self.assertEqual(2, result['endpoints'][TARGET]['state'])


if __name__ == '__main__':
    unittest.main()
