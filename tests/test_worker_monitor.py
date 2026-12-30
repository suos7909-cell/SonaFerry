"""RVC processed-monitor behavior without Torch, GPU or real audio devices."""
from contextlib import contextmanager
import contextlib
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import queue
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from voice_studio import worker
from voice_studio.domain import AudioSettings
from voice_studio.processed_monitor import ProcessedMonitor, WasapiMonitorBackend
from voice_studio.audio_pool import BlockPool
from voice_studio.audio_latency import BlockTiming, InputStamp


class MonitorBackend:
    def __init__(self):
        self.order, self.threads, self.streams = [], [], []
        self.fail = None
        self.callback = None

    @contextmanager
    def monitor_context(self):
        self.order.append('enter')
        self.threads.append(threading.get_ident())
        if self.fail == 'context':
            raise RuntimeError('fake MTA initialization failed')
        state = dict(initialized=True, released=False)
        try:
            yield state
        finally:
            self.order.append('exit')
            self.threads.append(threading.get_ident())
            state['released'] = state.get('streams_closed', True)

    def preflight_monitor(self, key):
        self.order.append('preflight')
        self.threads.append(threading.get_ident())
        if key == 'bad-device':
            raise ValueError('fake physical endpoint unavailable')
        return dict(output_device=dict(key=key, name='Fake headphones', index=9))

    def open_monitor(self, plan, callback, cancellation):
        self.order.append('open')
        self.threads.append(threading.get_ident())
        self.callback = callback
        stream = SimpleNamespace(active=True, closed=False)
        self.streams.append(stream)
        return [stream], dict(test_only=True)

    def close_monitor(self, streams):
        self.order.append('close')
        self.threads.append(threading.get_ident())
        if self.fail == 'close':
            raise RuntimeError('fake monitor close failed')
        for stream in streams:
            stream.active, stream.closed = False, True


class ProcessedMonitorTests(unittest.TestCase):
    def setUp(self):
        self.backend, self.events = MonitorBackend(), []
        self.cancel = threading.Event()
        self.monitor = ProcessedMonitor(self.backend, 9600, self.cancel,
            lambda event, **data: self.events.append(dict(event=event, **data)))
        self.addCleanup(self.monitor.stop)

    def wait_for(self, predicate):
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.002)
        self.fail('Monitor worker did not settle')

    def open(self):
        self.monitor.start()
        self.monitor.request('physical-headphones')
        self.wait_for(lambda: self.monitor.snapshot()['enabled'])

    def test_actual_open_ack_and_repeated_disable_are_on_the_owner_context(self):
        self.open()
        self.assertEqual(self.events[-1]['state'], 'running')
        self.monitor.request('')
        self.wait_for(lambda: self.events[-1]['state'] == 'disabled')
        count = len(self.events)
        self.monitor.request('')
        self.wait_for(lambda: len(self.events) > count)
        report = self.monitor.stop()
        self.assertTrue(report['cleanup_complete'])
        self.assertTrue(report['thread_context']['released'])
        self.assertLess(self.backend.order.index('enter'), self.backend.order.index('open'))
        self.assertLess(self.backend.order.index('close'), self.backend.order.index('exit'))
        self.assertEqual(len(set(self.backend.threads)), 1)
        self.assertNotEqual(self.backend.threads[0], threading.get_ident())

    def test_only_the_processed_stereo_pcm_is_played_in_exact_order(self):
        self.open()
        pcm = np.column_stack((np.linspace(-.2, .2, 9600, dtype=np.float32),
                               np.linspace(.1, -.1, 9600, dtype=np.float32)))
        self.monitor.produce(pcm)
        self.wait_for(lambda: self.monitor.snapshot()['published_frames'] == 9600)
        rendered = []
        reserve = self.monitor.snapshot()['playback_reserve_frames']
        for _ in range((9600+reserve+959)//960):
            block = np.empty((960, 2), np.float32)
            self.backend.callback(block, 960, {}, False)
            rendered.append(block)
        rendered = np.concatenate(rendered)
        np.testing.assert_array_equal(rendered[reserve+240:reserve+9600], pcm[240:])

    def test_monitor_keeps_raw_underruns_separate_from_initial_wait(self):
        self.open()
        data = np.empty((960,2), np.float32)
        for _ in range(4):
            self.backend.callback(data,960,{},False)
        initial = self.monitor.snapshot()
        self.assertEqual(initial['underruns'], 4)
        self.assertEqual(initial['startup_underruns'], 4)
        self.assertEqual(initial['playback_underruns'], 0)
        self.monitor.produce(np.full((9600,2), .05, np.float32))
        self.wait_for(lambda: self.monitor.snapshot()['published_frames'] == 9600)
        for _ in range((9600 + initial['playback_reserve_frames'])//960 + 1):
            self.backend.callback(data, 960, {}, False)
        report = self.monitor.stop()
        self.assertEqual(report['underruns'], 5)
        self.assertEqual(report['startup_underruns'], 4)
        self.assertEqual(report['playback_underruns'], 1)

    def test_bad_endpoint_or_disconnect_does_not_cancel_main_output(self):
        self.monitor.start()
        self.monitor.request('bad-device')
        self.wait_for(lambda: self.events and self.events[-1]['state'] == 'failed')
        self.assertNotIn('open', self.backend.order)
        self.monitor.request('physical-headphones')
        self.wait_for(lambda: self.monitor.snapshot()['enabled'])
        self.backend.streams[-1].active = False
        self.wait_for(lambda: self.events[-1]['state'] == 'disconnected')
        self.assertFalse(self.cancel.is_set())
        self.assertTrue(self.backend.streams[-1].closed)

    def test_full_pool_mutes_and_discards_old_pcm_without_stopping_session(self):
        self.open()
        for value in [.1, .2, .3]:
            before = self.monitor.snapshot()['published_frames']
            self.monitor.produce(np.full((9600, 2), value, np.float32))
            self.wait_for(lambda: self.monitor.snapshot()['published_frames'] > before
                          or self.monitor.snapshot()['state'] == 'failed')
        self.assertEqual(self.events[-1]['state'], 'failed')
        self.assertEqual(self.monitor.snapshot()['pending_frames'], 0)
        rendered = np.ones((960, 2), np.float32)
        self.backend.callback(rendered, 960, {}, False)
        np.testing.assert_array_equal(rendered, 0)
        self.assertFalse(self.cancel.is_set())

    def test_close_failure_is_uncertain_and_callback_is_muted(self):
        self.open()
        self.backend.fail = 'close'
        self.monitor.request('')
        self.wait_for(lambda: self.events[-1]['state'] == 'failed')
        self.assertEqual(self.events[-1]['output_key'], '')
        self.assertFalse(self.monitor.stop()['cleanup_complete'])
        rendered = np.ones((960, 2), np.float32)
        self.backend.callback(rendered, 960, {}, False)
        np.testing.assert_array_equal(rendered, 0)
        self.assertFalse(self.cancel.is_set())

    def test_dead_lifecycle_owner_replies_failure_instead_of_silently_queuing(self):
        self.backend.fail = 'context'
        self.monitor.start()
        self.wait_for(lambda: self.events and self.events[-1]['state'] == 'failed')
        self.wait_for(lambda: not self.monitor._thread.is_alive())
        count = len(self.events)
        self.monitor.request('physical-headphones')
        self.assertGreater(len(self.events), count)
        self.assertEqual(self.events[-1]['state'], 'failed')
        self.assertEqual(self.events[-1]['output_key'], 'physical-headphones')
        self.assertFalse(self.cancel.is_set())

    def test_real_playback_timing_event_preserves_source_and_generation(self):
        self.open()
        timing = BlockTiming(InputStamp(sample_position=123, captured_at=1., ready_at=1.01, adc_at=.99),
            processing_started_at=1.02, processing_finished_at=1.03, enqueued_at=1.04, generation=7)
        self.monitor.produce(np.full((9600, 2), .1, np.float32), timing=timing)
        self.wait_for(lambda: self.monitor.snapshot()['published_frames'] == 9600)
        for _ in range(5):
            self.backend.callback(np.empty((960, 2), np.float32), 960, {}, False)
        events = []
        def got_event():
            events.extend(self.monitor.drain_playback_events())
            return bool(events)
        self.wait_for(got_event)
        self.assertIs(events[0].timing, timing)
        self.assertEqual(events[0].timing.generation, 7)
        self.assertEqual(events[0].timing.source.sample_position, 123)


class BackendPolicyTests(unittest.TestCase):
    def test_mta_success_and_s_false_are_released_once_and_failure_is_not(self):
        import ctypes
        from voice_studio import processed_monitor as module
        for result in [0, 1, -2147417850]:
            ole = Mock()
            ole.CoInitializeEx.return_value = result
            backend = WasapiMonitorBackend(Mock(), Mock())
            with patch.object(module.sys, 'platform', 'win32'), patch.object(ctypes, 'WinDLL', return_value=ole, create=True):
                if result < 0:
                    with self.assertRaises(RuntimeError):
                        with backend.monitor_context():
                            self.fail('Failed COM context must not enter')
                    ole.CoUninitialize.assert_not_called()
                else:
                    with backend.monitor_context() as state:
                        ole.CoUninitialize.assert_not_called()
                    ole.CoUninitialize.assert_called_once_with()
                    self.assertTrue(state['released'])

    def test_preflight_requires_exact_physical_render_and_checks_48k_stereo(self):
        device = dict(index=9, classification='physical', virtual=False, identity_status='resolved',
            hostapi_name='Windows WASAPI', endpoint_flow=0, endpoint_state=1,
            endpoint_loopback=None, endpoint_id='headphones')
        sd = Mock()
        from voice_studio import runtime
        backend = WasapiMonitorBackend(sd, lambda: [device])
        with patch.object(runtime, 'choose_device', return_value=device):
            backend.preflight_monitor('explicit-key')
        sd.check_output_settings.assert_called_once()
        self.assertEqual(sd.check_output_settings.call_args.kwargs['samplerate'], 48000)
        self.assertEqual(sd.check_output_settings.call_args.kwargs['channels'], 2)
        for change in [dict(classification='virtual'), dict(identity_status='unresolved'),
                       dict(endpoint_flow=1), dict(endpoint_loopback=True)]:
            with patch.object(runtime, 'choose_device', return_value=dict(device, **change)), self.assertRaises(ValueError):
                backend.preflight_monitor('explicit-key')


class WorkerMonitorTests(unittest.TestCase):
    def session(self, preference='saved-headphones'):
        session = worker.Session.__new__(worker.Session)
        session.settings = AudioSettings(monitor_key=preference)
        session.cancel = threading.Event()
        session.commands = queue.Queue()
        session.monitor = Mock()
        session.monitor.snapshot.return_value = dict(enabled=True, state='running', underruns=0,
            dropped_blocks=0, callback_status=0, cleanup_complete=True)
        session.monitor.stop.return_value = dict(cleanup_complete=True, enabled=False, state='disabled')
        session.model = SimpleNamespace(index=None)
        session.kernel = SimpleNamespace(rvc=Mock(), gui_config=SimpleNamespace(), noise_rack=None)
        session.output_levels = None
        return session

    def test_stop_arriving_during_feed_health_check_is_not_a_device_disconnect(self):
        session = self.session()
        class StoppingFeed:
            @property
            def active(self):
                # Reproduce Stop between the loop condition and the native
                # sink's active property, which observes that same event.
                session.cancel.set()
                return False
        self.assertFalse(session.cancel.is_set())
        with self.assertRaises(worker.AudioStreamOpenCancelled):
            session._check_streams([SimpleNamespace(active=True), StoppingFeed()])

    def test_unrequested_disconnect_still_fails_the_main_route(self):
        session = self.session()
        with self.assertRaisesRegex(RuntimeError, '音频设备已断开'):
            session._check_streams([SimpleNamespace(active=False)])
        self.assertFalse(session.cancel.is_set())

    def test_dynamic_command_keeps_saved_monitor_preference_and_later_pitch_updates_work(self):
        session = self.session()
        session.commands.put(dict(command='monitor', output_key=''))
        session.commands.put(dict(command='parameters', settings=asdict(replace(session.settings, pitch=3))))
        with patch.object(worker, 'entitlement', return_value=None), patch.object(worker, 'emit') as emitted:
            session._parameters()
        session.monitor.request.assert_called_once_with('')
        self.assertEqual(session.monitor_intent_key, '')
        self.assertEqual(session.settings.monitor_key, 'saved-headphones')
        self.assertEqual(session.settings.pitch, 3)
        self.assertFalse(any(call.args[0] == 'error' for call in emitted.call_args_list))

    def test_performance_rebuild_uses_actual_intent_instead_of_saved_preference(self):
        for intent in ['', 'explicit-headphones']:
            session = self.session()
            session.monitor_intent_key = intent
            old = session.monitor
            with patch.object(worker, 'ProcessedMonitor') as factory, patch.object(worker, 'WasapiMonitorBackend'):
                new = factory.return_value
                session._close_monitor()
                session._start_monitor(Mock(), 17280)
            old.stop.assert_called_once()
            self.assertEqual(factory.call_args.args[1], 17280)
            new.request.assert_called_once_with(intent)
            self.assertEqual(session.settings.monitor_key, 'saved-headphones')

    def test_startup_preference_is_an_explicit_request_and_not_a_predicted_running_ack(self):
        session = self.session()
        session.monitor = None
        with patch.object(worker, 'ProcessedMonitor') as factory, patch.object(worker, 'WasapiMonitorBackend'), \
                patch.object(worker, 'emit') as emitted:
            session._start_monitor(Mock(), 9600)
        factory.return_value.start.assert_called_once()
        factory.return_value.request.assert_called_once_with('saved-headphones')
        self.assertFalse(any(call.args[0] == 'monitor' and call.kwargs.get('state') == 'running'
                             for call in emitted.call_args_list))

    def test_monitor_failure_and_parameter_change_are_separate_from_main_audio_health(self):
        session = self.session()
        session.monitor.request.side_effect = ValueError('bad endpoint key')
        session.commands.put(dict(command='monitor', output_key='bad'))
        with patch.object(worker, 'emit') as emitted:
            session._parameters()
        self.assertFalse(session.cancel.is_set())
        self.assertTrue(any(call.args[0] == 'monitor' and call.kwargs['state'] == 'failed'
                            for call in emitted.call_args_list))
        self.assertFalse(any(call.args[0] == 'error' for call in emitted.call_args_list))

    def test_main_protocol_advertises_capability_and_accepts_active_monitor(self):
        session = SimpleNamespace(active=True, cancel=threading.Event(), commands=queue.Queue(),
                                  thread=SimpleNamespace(ident=None, is_alive=lambda: True))
        packets = [dict(command='monitor', output_key='headphones'), dict(command='exit')]
        # Install an already-live Session after the fake start request.
        session.settings = SimpleNamespace(index_rate=0)
        session.asset_root = 'memory'
        session.thread.start = Mock()
        session.thread.is_alive = lambda: False
        packets.insert(0, dict(command='start', settings={}, asset_root='memory'))
        with patch.object(worker, 'Session', return_value=session), patch.object(worker, 'prepare_engine'), \
                patch.object(worker, 'emit') as emitted, patch.object(sys, 'stdout', io.StringIO()), \
                patch.object(sys, 'stdin', io.StringIO(''.join(json.dumps(x)+'\n' for x in packets))):
            worker.main()
        ready = next(call for call in emitted.call_args_list if call.args[0] == 'ready')
        self.assertIs(ready.kwargs.get('supports_dynamic_monitor'), True)
        self.assertEqual(session.commands.get_nowait(), packets[1])

    def test_standard_and_feed_main_open_groups_never_include_optional_monitor(self):
        for native in [False, True]:
            session = self.session('unavailable-headphones')
            session.monitor = None
            session.settings = replace(session.settings, input_key='mic', output_key='virtual')
            session.audio_sink = dict(capture_endpoint_id='feed-capture') if native else None
            session._start_monitor = Mock()
            devices = dict(mic=dict(index=1, classification='physical', hostapi_name='Windows WASAPI',
                                   max_input_channels=1, endpoint_id='microphone'),
                           virtual=dict(index=2, classification='virtual', hostapi_name='Windows WASAPI',
                                        endpoint_id='main-output'))
            sd, sink, groups = Mock(), Mock(), []
            sink.snapshot.return_value = {}
            def opened(sd, specs, cancel, **kwargs):
                if kwargs.get('before_attempt'):
                    kwargs['before_attempt']()
                groups.append([spec['name'] for spec in specs])
                return [SimpleNamespace(active=True) for _ in specs], dict(fallback_used=False)
            with patch.object(worker, 'audio_devices', return_value=list(devices.values())), \
                    patch.object(worker, 'choose_device', side_effect=lambda rows, key, direction: devices[key]), \
                    patch.object(worker, 'open_audio_streams', side_effect=opened), patch.object(worker, 'emit'), \
                    patch('voice_studio.audio_sinks.create_audio_sink', return_value=sink):
                session._open_streams([], sd, session.settings, 9600, BlockPool)
            self.assertEqual(groups, [['input']] if native else [['input', 'output']])
            session._start_monitor.assert_called_once()
            self.assertEqual(session._start_monitor.call_args.args[:2], (sd, 9600))

    def run_early_failure(self, monitor_closed, *, main_close_error=None):
        session = self.session()
        session.asset_root = 'memory-only'
        session.active = False
        session._select_and_prepare_backend = Mock(side_effect=RuntimeError('fake before audio open'))
        session._close_monitor = Mock(return_value=monitor_closed)
        session._stop_recording = Mock()
        fake_torch = SimpleNamespace(set_flush_denormal=Mock())
        with patch.dict(sys.modules, {'torch': fake_torch,
                'voice_studio.kernel': SimpleNamespace(RealtimeKernel=Mock())}), \
                patch.object(worker, 'os', SimpleNamespace(name='posix', environ={})), \
                patch.object(worker, 'close_audio_streams', side_effect=main_close_error), \
                patch.object(worker, 'emit') as emitted, contextlib.redirect_stderr(io.StringIO()):
            session.run()
        idle = [call.kwargs for call in emitted.call_args_list
                if call.args[0] == 'state' and call.kwargs.get('state') == 'idle']
        self.assertEqual(len(idle), 1)
        return session, idle[0]

    def test_uncertain_final_monitor_cleanup_marks_session_unreusable(self):
        session, idle = self.run_early_failure(False)
        self.assertIs(idle.get('cleanup_ok'), False)
        self.assertIs(session.cleanup_ok, False)
        self.assertIs(session.reusable, False)

    def test_confirmed_cleanup_reports_true_and_main_close_failure_reports_false(self):
        from voice_studio.audio_streams import AudioStreamCleanupError
        session, idle = self.run_early_failure(True)
        self.assertIs(idle.get('cleanup_ok'), True)
        self.assertIs(session.reusable, True)
        session, idle = self.run_early_failure(True, main_close_error=AudioStreamCleanupError('fake close failure'))
        self.assertIs(idle.get('cleanup_ok'), False)
        self.assertIs(session.reusable, False)

    def test_cleanup_failure_prevents_cross_session_start_and_repeats_failure_marker(self):
        old = SimpleNamespace(active=True, cancel=threading.Event(), cleanup_ok=False, reusable=False,
            commands=queue.Queue(), settings=SimpleNamespace(index_rate=0), asset_root='memory',
            thread=SimpleNamespace(ident=None, start=Mock(), is_alive=lambda: False))
        packets = [dict(command='start', settings={}, asset_root='memory'),
                   dict(command='start', settings={}, asset_root='memory'), dict(command='exit')]
        with patch.object(worker, 'Session', return_value=old) as constructor, \
                patch.object(worker, 'prepare_engine'), patch.object(worker, 'emit') as emitted, \
                patch.object(sys, 'stdout', io.StringIO()), \
                patch.object(sys, 'stdin', io.StringIO(''.join(json.dumps(x)+'\n' for x in packets))):
            worker.main()
        self.assertEqual(constructor.call_count, 1)
        self.assertTrue(any(call.args[0] == 'state' and call.kwargs.get('cleanup_ok') is False
                            for call in emitted.call_args_list))


if __name__ == '__main__':
    unittest.main()
