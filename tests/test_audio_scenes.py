"""Exercise disk-backed scene transactions without changing Windows audio."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
try:
    from voice_studio.audio_scenes import AudioSceneController
except ModuleNotFoundError:
    AudioSceneController = None


ORIGINAL = {'0:0': 'speakers', '0:1': 'display', '0:2': 'speakers',
            '1:0': 'mic', '1:1': 'mic', '1:2': 'webcam'}
GAME = {'0:0': 'headset', '0:1': 'headset', '0:2': 'headset',
        '1:0': 'headset-mic', '1:1': 'headset-mic', '1:2': 'headset-mic'}
DAILY = {'0:0': 'speakers', '0:1': 'speakers', '0:2': 'speakers',
         '1:0': 'mic', '1:1': 'mic', '1:2': 'mic'}


class FakeAudio:
    def __init__(self):
        self.current = dict(ORIGINAL)
        self.rows = [dict(id=identifier, endpoint_id=identifier, name='Same name', flow=flow,
                          state=1, classification='physical') for flow, names in (
                              (0, ('speakers', 'display', 'headset')),
                              (1, ('mic', 'webcam', 'headset-mic'))) for identifier in names]
        self.rows.append(dict(id='virtual', endpoint_id='virtual', name='Same name', flow=1,
                              state=1, classification='virtual'))
        self.calls = 0
        self.fail_at = set()
        self.corrupt_at = set()
        self.on_write = None
        self.endpoint_reads = 0
        self.default_reads = 0

    def endpoints(self):
        self.endpoint_reads += 1
        return copy.deepcopy(self.rows)

    def defaults(self):
        self.default_reads += 1
        return dict(self.current)

    def set_default(self, endpoint, role):
        self.calls += 1
        if self.on_write:
            self.on_write(endpoint, role)
        if self.calls in self.fail_at:
            raise OSError('write rejected')
        row = next(row for row in self.rows if row['id'] == endpoint)
        self.current[f"{row['flow']}:{role}"] = 'display' if self.calls in self.corrupt_at else endpoint


class CoupledAudio(FakeAudio):
    def __init__(self, *, bidirectional=False):
        super().__init__()
        self.bidirectional = bidirectional

    def set_default(self, endpoint, role):
        super().set_default(endpoint, role)
        flow = next(row['flow'] for row in self.rows if row['id'] == endpoint)
        if role == 0 or self.bidirectional and role == 1:
            self.current[f'{flow}:{1 - role}'] = endpoint


class AudioSceneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='voxmod-scene-test-')
        self.root = Path(self.temp.name)
        self.audio = FakeAudio()

    def tearDown(self):
        self.temp.cleanup()

    def service(self):
        self.assertIsNotNone(AudioSceneController, 'A transactional scene controller is required')
        return AudioSceneController(self.root, audio=self.audio)

    def saved(self):
        service = self.service()
        service.save_scene('game', 'headset-mic', 'headset')
        service.save_scene('daily', 'mic', 'speakers')
        return service

    def test_save_is_read_only_and_uses_exact_identity_despite_duplicate_names(self):
        service = self.saved()
        self.assertEqual(ORIGINAL, self.audio.current)
        self.assertEqual(0, self.audio.calls)
        service.apply_scene('game')
        self.assertEqual(GAME, self.audio.current)

    def test_first_baseline_and_app_snapshot_survive_repeated_switches_and_restart(self):
        service = self.saved()
        first = dict(input_key='first-mic', preview_output_id='old-output', preview_output_present=False)
        service.apply_scene('game', first)
        service.apply_scene('daily', dict(input_key='second-mic', preview_output_id='new-output', preview_output_present=True))
        self.assertEqual(DAILY, self.audio.current)
        result = self.service().restore()
        self.assertEqual(ORIGINAL, self.audio.current)
        self.assertEqual(first, result['app_settings'])
        self.assertTrue(result['complete'])
        self.assertFalse((self.root / 'audio-scene-backup.json').exists())

    def test_invalid_or_unavailable_profile_never_changes_defaults(self):
        service = self.service()
        for source, target in (('virtual', 'headset'), ('headset', 'speakers'), ('missing', 'headset')):
            with self.subTest(source=source), self.assertRaises(ValueError):
                service.save_scene('game', source, target)
        service.save_scene('game', 'headset-mic', 'headset')
        self.audio.rows = [row for row in self.audio.rows if row['id'] != 'headset']
        with self.assertRaises(ValueError):
            service.apply_scene('game')
        self.assertEqual(ORIGINAL, self.audio.current)
        self.assertFalse((self.root / 'audio-scene-backup.json').exists())

    def test_failed_role_write_rolls_back_without_leaving_a_false_active_scene(self):
        service = self.saved()
        self.audio.fail_at = {3}
        with self.assertRaises(OSError):
            service.apply_scene('game')
        self.assertEqual(ORIGINAL, self.audio.current)
        self.assertFalse((self.root / 'audio-scene-backup.json').exists())

    def test_third_endpoint_after_write_is_preserved_and_recovery_record_retained(self):
        service = self.saved()
        self.audio.corrupt_at = {1}
        with self.assertRaises((ValueError, OSError, RuntimeError)):
            service.apply_scene('game')
        self.assertEqual(dict(ORIGINAL, **{'0:0': 'display'}), self.audio.current)
        self.assertTrue(service.backup_path.exists())

    def test_callback_failure_on_second_switch_returns_to_game_not_first_baseline(self):
        service = self.saved()
        service.apply_scene('game', dict(input_key='first'))
        before_journal = (self.root / 'audio-scene-backup.json').read_bytes()
        app = {'input': 'game'}
        def broken_save(scene):
            app['input'] = 'daily'
            raise OSError('preference disk failed')
        with self.assertRaisesRegex(OSError, 'preference disk failed'):
            service.apply_scene('daily', apply_app=broken_save, rollback_app=lambda: app.update(input='game'))
        self.assertEqual(GAME, self.audio.current)
        self.assertEqual('game', app['input'])
        self.assertEqual(before_journal, (self.root / 'audio-scene-backup.json').read_bytes())

    def test_journal_is_durable_before_first_windows_write(self):
        service = self.saved()
        snapshots = []
        self.audio.on_write = lambda endpoint, role: snapshots.append(json.loads((self.root / 'audio-scene-backup.json').read_text(encoding='utf-8')))
        service.apply_scene('game')
        self.assertTrue(snapshots)
        self.assertEqual(ORIGINAL, snapshots[0]['original'])

    def test_failed_journal_preparation_changes_neither_windows_nor_app(self):
        service = self.saved()
        app = {'changed': False}
        with patch('voice_studio.audio_scenes.atomic_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                service.apply_scene('game', apply_app=lambda scene: app.update(changed=True),
                                    rollback_app=lambda: app.update(changed=False))
        self.assertEqual(ORIGINAL, self.audio.current)
        self.assertFalse(app['changed'])
        self.assertEqual(0, self.audio.calls)

    def test_external_role_is_preserved_while_owned_roles_restore(self):
        service = self.saved()
        service.apply_scene('game')
        self.audio.current['0:2'] = 'display'
        result = service.restore()
        expected = dict(ORIGINAL, **{'0:2': 'display'})
        self.assertEqual(expected, self.audio.current)
        self.assertEqual(['0:2'], result['preserved'])
        self.assertTrue(result['complete'])
        self.assertFalse((self.root / 'audio-scene-backup.json').exists())

    def test_missing_original_keeps_only_owned_unrestored_roles_pending_and_retryable(self):
        service = self.saved()
        service.apply_scene('game')
        display = next(row for row in self.audio.rows if row['id'] == 'display')
        self.audio.rows.remove(display)
        result = service.restore()
        self.assertFalse(result['complete'])
        self.assertEqual(['0:1'], [item['role'] for item in result['pending']])
        self.assertEqual('headset', self.audio.current['0:1'])
        self.assertEqual('speakers', self.audio.current['0:0'])
        self.assertTrue((self.root / 'audio-scene-backup.json').exists())
        self.audio.rows.append(display)
        self.assertTrue(self.service().restore()['complete'])
        self.assertEqual(ORIGINAL, self.audio.current)

    def test_failed_restore_app_save_rolls_back_to_current_scene_and_keeps_recovery(self):
        service = self.saved()
        service.apply_scene('game', dict(input_key='original'))
        app = {'input': 'game'}
        def fail(value):
            app['input'] = value['input_key']
            raise OSError('save failed')
        with self.assertRaises(OSError):
            service.restore(apply_app=fail, rollback_app=lambda: app.update(input='game'))
        self.assertEqual(GAME, self.audio.current)
        self.assertEqual('game', app['input'])
        self.assertTrue((self.root / 'audio-scene-backup.json').exists())

    def test_legacy_default_change_blocks_new_baseline_but_route_only_backup_does_not(self):
        service = self.saved()
        path = self.root / 'audio-route-backup.json'
        path.write_text(json.dumps(dict(defaults_changed=True)), encoding='utf-8')
        with self.assertRaises(ValueError):
            service.apply_scene('game')
        self.assertEqual(ORIGINAL, self.audio.current)
        path.write_text(json.dumps(dict(defaults_changed=False)), encoding='utf-8')
        service.apply_scene('game')
        self.assertEqual(GAME, self.audio.current)

    def test_summary_reuses_supplied_inventory_without_endpoint_reads_or_writes(self):
        service = self.saved()
        inventory = service.inventory()
        reads = (self.audio.endpoint_reads, self.audio.default_reads)
        summary = service.summary(inventory=inventory)
        self.assertEqual(reads, (self.audio.endpoint_reads, self.audio.default_reads))
        self.assertTrue(summary['scenes']['game']['available'])
        self.assertFalse(summary['restore_available'])
        self.assertEqual(0, self.audio.calls)

    def test_interrupted_second_apply_keeps_pending_new_value_owned_after_partial_restore(self):
        service = self.saved()
        service.apply_scene('game')
        path = self.root / 'audio-scene-backup.json'
        journal = json.loads(path.read_text(encoding='utf-8'))
        journal.update(phase='prepared', operation=dict(before=GAME, target=DAILY, roles=list(DAILY)))
        path.write_text(json.dumps(journal), encoding='utf-8')
        self.audio.current = dict(DAILY)
        display = next(row for row in self.audio.rows if row['id'] == 'display')
        self.audio.rows.remove(display)
        first = service.restore()
        self.assertEqual(['0:1'], [item['role'] for item in first['pending']])
        self.audio.rows.append(display)
        second = self.service().restore()
        self.assertEqual([], second['preserved'])
        self.assertEqual(ORIGINAL, self.audio.current)

    def test_failed_final_commit_compensates_both_app_and_windows_to_previous_scene(self):
        service = self.saved()
        service.apply_scene('game')
        previous = (self.root / 'audio-scene-backup.json').read_bytes()
        from voice_studio.domain import atomic_json
        failures = [True]
        def fail_commit(path, value):
            if path.name == 'audio-scene-backup.json' and value['phase'] == 'applied' and failures:
                failures.pop()
                raise OSError('commit failed')
            atomic_json(path, value)
        app = {'scene': 'game'}
        with patch('voice_studio.audio_scenes.atomic_json', side_effect=fail_commit):
            with self.assertRaisesRegex(OSError, 'commit failed'):
                service.apply_scene('daily', apply_app=lambda scene: app.update(scene=scene['id']),
                                    rollback_app=lambda: app.update(scene='game'))
        self.assertEqual(GAME, self.audio.current)
        self.assertEqual('game', app['scene'])
        self.assertEqual(previous, (self.root / 'audio-scene-backup.json').read_bytes())

    def test_failed_rollback_keeps_durable_ownership_for_later_recovery(self):
        service = self.saved()
        self.audio.fail_at = {3, 4}
        with self.assertRaisesRegex(RuntimeError, '恢复尚未完成'):
            service.apply_scene('game')
        self.assertTrue((self.root / 'audio-scene-backup.json').exists())
        self.assertNotEqual(ORIGINAL, self.audio.current)
        self.assertTrue(self.service().restore()['complete'])
        self.assertEqual(ORIGINAL, self.audio.current)

    def test_external_change_before_untouched_role_is_not_overwritten_by_rollback(self):
        service = self.saved()
        def external_change(endpoint, role):
            self.audio.current['0:2'] = 'display'
            self.audio.on_write = None
        self.audio.on_write = external_change
        with self.assertRaises((ValueError, RuntimeError)):
            service.apply_scene('game')
        self.assertEqual(dict(ORIGINAL, **{'0:2': 'display'}), self.audio.current)

    def test_coupled_console_write_is_not_mistaken_for_external_change(self):
        self.audio = CoupledAudio()
        service = self.saved()
        service.apply_scene('game')
        self.assertEqual(GAME, self.audio.current)
        self.assertTrue(service.restore()['complete'])
        self.assertEqual(ORIGINAL, self.audio.current)

    def test_coupled_callback_failure_rolls_back_all_roles_to_exact_operation_before(self):
        self.audio = CoupledAudio()
        service = self.saved()
        def fail(scene):
            raise OSError('preference failed')
        with self.assertRaisesRegex(OSError, 'preference failed'):
            service.apply_scene('game', apply_app=fail, rollback_app=lambda: None)
        self.assertEqual(ORIGINAL, self.audio.current)
        self.assertFalse(service.backup_path.exists())

    def test_restore_repairs_a_preserved_external_role_changed_by_console_coupling(self):
        self.audio = CoupledAudio()
        self.audio.rows.append(dict(id='dock', endpoint_id='dock', name='Dock', flow=0,
                                    state=1, classification='physical'))
        service = self.saved()
        service.apply_scene('game')
        self.audio.current['0:1'] = 'dock'
        result = service.restore()
        self.assertEqual(dict(ORIGINAL, **{'0:1': 'dock'}), self.audio.current)
        self.assertEqual(['0:1'], result['preserved'])
        self.assertTrue(result['complete'])

    def test_bidirectional_coupling_with_split_original_is_bounded_and_never_claims_restored(self):
        self.audio = CoupledAudio(bidirectional=True)
        service = self.saved()
        service.apply_scene('game')
        calls = self.audio.calls
        with self.assertRaises((ValueError, RuntimeError)):
            service.restore()
        self.assertTrue(service.backup_path.exists())
        self.assertLess(self.audio.calls - calls, 50)

    def test_external_target_selected_before_any_write_is_rejected(self):
        service = self.saved()
        original_read = self.audio.defaults
        reads = [0]
        def changed_read():
            reads[0] += 1
            if reads[0] == 2:
                self.audio.current['0:0'] = 'headset'
            return original_read()
        self.audio.defaults = changed_read
        with self.assertRaises(ValueError):
            service.apply_scene('game')
        self.assertEqual(0, self.audio.calls)
        self.assertEqual(dict(ORIGINAL, **{'0:0': 'headset'}), self.audio.current)

    def test_retry_keeps_third_endpoint_observed_during_failed_apply(self):
        service = self.saved()
        self.audio.corrupt_at = {1}
        with self.assertRaises((ValueError, RuntimeError)):
            service.apply_scene('game')
        result = self.service().restore()
        self.assertTrue(result['complete'])
        self.assertIn('0:0', result['preserved'])
        self.assertEqual(dict(ORIGINAL, **{'0:0': 'display'}), self.audio.current)

    def test_interrupted_restore_remembers_external_role_overwritten_by_its_own_coupling(self):
        self.audio = CoupledAudio()
        self.audio.rows.append(dict(id='dock', endpoint_id='dock', name='Dock', flow=0,
                                    state=1, classification='physical'))
        service = self.saved()
        service.apply_scene('game')
        journal = json.loads(service.backup_path.read_text(encoding='utf-8'))
        before = dict(GAME, **{'0:1': 'dock'})
        target = dict(ORIGINAL, **{'0:1': 'dock'})
        journal.update(phase='prepared', preserved_defaults={'0:1': 'dock'},
                       operation=dict(before=before, target=target, roles=['0:0', '0:2', '1:0', '1:1', '1:2'],
                                      owned_values={'0:0': ['speakers'], '0:1': ['speakers'], '0:2': ['speakers']}))
        service.backup_path.write_text(json.dumps(journal), encoding='utf-8')
        self.audio.current.update({'0:0': 'speakers', '0:1': 'speakers'})
        result = self.service().restore()
        self.assertTrue(result['complete'])
        self.assertIn('0:1', result['preserved'])
        self.assertEqual(target, self.audio.current)

    def test_profile_metadata_cannot_change_the_scene_identity_passed_to_app(self):
        service = self.saved()
        data = json.loads(service.path.read_text(encoding='utf-8'))
        data['scenes']['game']['id'] = 'daily'
        service.path.write_text(json.dumps(data), encoding='utf-8')
        applied = []
        service.apply_scene('game', apply_app=lambda scene: applied.append(scene['id']), rollback_app=lambda: None)
        self.assertEqual(['game'], applied)

    def test_nested_other_controller_cannot_overwrite_the_first_baseline(self):
        service = self.saved()
        def nested(scene):
            with self.assertRaises(ValueError):
                self.service().apply_scene('daily')
        service.apply_scene('game', apply_app=nested, rollback_app=lambda: None)
        self.assertEqual(GAME, self.audio.current)
        service.restore()
        self.assertEqual(ORIGINAL, self.audio.current)

    def test_malformed_recovery_record_is_reported_without_deleting_or_mutating(self):
        service = self.saved()
        service.apply_scene('game')
        path = self.root / 'audio-scene-backup.json'
        data = json.loads(path.read_text(encoding='utf-8'))
        del data['scene_id']
        path.write_text(json.dumps(data), encoding='utf-8')
        summary = service.summary()
        self.assertTrue(summary['restore_available'])
        self.assertTrue(summary['recovery_error'])
        self.assertEqual(GAME, self.audio.current)
        self.assertTrue(path.exists())


if __name__ == '__main__':
    unittest.main()
