"""Lifecycle tests with fake devices/model; no real inference or audio streams."""
from pathlib import Path
from unittest import mock
import contextlib
import importlib.util
import io
import json
import sys
import threading
import time
import unittest

import numpy as np
import soxr

SCRIPT = Path(__file__).resolve().parents[1] / 'src' / 'voice_studio' / 'xvc_live.py'
spec = importlib.util.spec_from_file_location('xvc_live_under_test', SCRIPT)
live = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = live
spec.loader.exec_module(live)


class FakeSink:
    def __init__(self, backend):
        self.backend = backend
        self.packets = []
        self.closed = False

    def start(self):
        self.backend.order.append('sink_start')
        if self.backend.fail == 'sink_start':
            raise RuntimeError('fake sink start failure')

    def produce(self, audio):
        self.packets.append(audio.copy())
        return True

    def check_error(self):
        pass

    def snapshot(self):
        if self.backend.fail == 'sink_snapshot':
            raise RuntimeError('fake broken sink telemetry')
        result = dict(health_dropped=0, health_underruns=0, health_underrun_frames=0,
                    driver_dropped_stale_frames=0, driver_rejected_overflow_frames=0, dropped=0,
                    delivery_status='unverified_capture_running', test_only=True)
        result.update(self.backend.feed_overrides)
        return result

    def close(self):
        self.closed = True
        self.backend.order.append('sink_close')
        if self.backend.fail == 'sink_close':
            raise RuntimeError('fake sink close uncertainty')


class FakeCapture:
    def __init__(self, backend):
        self.backend = backend
        self.active = True
        self.closed = False


class FakeEngine:
    def __init__(self, backend):
        self.backend = backend
        self.calls = 0
        self.live_calls = 0
        self.closed = False

    def convert_window(self, samples):
        self.calls += 1
        if self.backend.capture is not None:
            self.live_calls += 1
        if self.backend.during_convert and self.live_calls == 2:
            self.backend.during_convert()
        if (self.backend.fail == 'model_output' and self.backend.capture is not None
                or self.backend.fail == 'warmup' and self.backend.capture is None):
            return np.full(38400, np.nan, dtype=np.float32)
        # Behavior fixture, never evidence of model/audio quality.
        if self.backend.identity:
            return samples.copy()
        return np.full(38400, .1, dtype=np.float32)

    def snapshot(self):
        if self.backend.fail == 'engine_snapshot':
            raise RuntimeError('fake broken engine telemetry')
        return dict(test_only=True, calls=self.calls)

    def close(self):
        self.closed = True
        self.backend.order.append('engine_close')


class FakeBackend:
    def __init__(self, fail=None, blocks=100):
        self.fail, self.blocks = fail, blocks
        self.order = []
        self.position = 0
        self.cancel = None
        self.during_convert = None
        self.identity = self.tone = self.near_silent = False
        self.engine = self.sink = self.capture = self.monitor = None
        self.monitor_key = None
        self.monitor_pcm = []
        self.monitor_threads = []
        self.monitor_open_entered = self.monitor_open_release = None
        self.monitor_context_threads = []
        self.yield_seconds = 0
        self.feed_overrides = {}
        self.defaults_value = {f'{flow}:{role}': f'endpoint-{flow}-{role}'
                               for flow in range(2) for role in range(3)}

    def probe(self):
        self.order.append('probe')
        return [dict(key='explicit-input', classification='physical')]

    def preflight(self, config):
        self.order.append('preflight')
        if self.fail == 'route':
            raise ValueError('fake invalid route')
        return dict(channels=1, input_device=dict(index=8, endpoint_id='physical-input'),
                    sink_spec=config.sink_spec)

    def read_defaults(self):
        self.order.append('read_defaults')
        return dict(self.defaults_value)

    def load_engine(self, reference, device_index):
        self.order.append('load_engine')
        self.assert_reference = str(reference)
        if self.fail == 'assets':
            raise FileNotFoundError('fake incomplete model')
        self.engine = FakeEngine(self)
        if self.fail == 'cancel_load':
            self.cancel.set()
        return self.engine

    def make_resampler(self, in_rate, out_rate):
        return soxr.ResampleStream(in_rate, out_rate, 1, dtype='float32', quality='HQ')

    def make_sink(self, spec, cancellation):
        self.order.append('make_sink')
        self.sink = FakeSink(self)
        return self.sink

    def open_capture(self, plan, callback, cancellation):
        self.order.append('open_capture')
        if self.fail == 'capture':
            raise RuntimeError('fake capture failure')
        self.callback = callback
        self.capture = FakeCapture(self)
        return [self.capture], dict(callback_ms=20, test_only=True)

    def close_capture(self, streams):
        for stream in streams:
            stream.closed, stream.active = True, False
        self.order.append('capture_close')
        if self.fail == 'capture_close':
            raise RuntimeError('fake capture close uncertainty')

    def preflight_monitor(self, key):
        self.order.append('monitor_preflight')
        self.monitor_threads.append(threading.get_ident())
        if key == 'bad-output' or self.fail == 'monitor_preflight':
            raise ValueError('fake invalid physical output')
        return dict(output_device=dict(index=9, key=key, name='Fake physical headphones'))

    @contextlib.contextmanager
    def monitor_context(self):
        self.order.append('monitor_context_enter')
        self.monitor_context_threads.append(threading.get_ident())
        if self.fail == 'monitor_com':
            raise RuntimeError('fake MTA initialization failure')
        state = dict(kind='fake_thread_context', initialized=True, released=False)
        try:
            yield state
        finally:
            self.order.append('monitor_context_exit')
            self.monitor_context_threads.append(threading.get_ident())
            state['released'] = state.get('streams_closed', True)

    def open_monitor(self, plan, callback, cancellation):
        self.order.append('monitor_open')
        self.monitor_threads.append(threading.get_ident())
        if self.monitor_open_entered is not None:
            self.monitor_open_entered.set()
            if not self.monitor_open_release.wait(2):
                raise RuntimeError('fake monitor open barrier timed out')
        if self.fail == 'monitor_open':
            raise RuntimeError('fake headphones unavailable')
        if self.fail == 'monitor_open_cleanup':
            from voice_studio.audio_streams import AudioStreamCleanupError
            raise AudioStreamCleanupError('fake unknown partially-open stream cleanup')
        self.monitor_key = plan['output_device']['key']
        self.monitor_callback = callback
        self.monitor = FakeCapture(self)
        return [self.monitor], dict(test_only=True, callback_ms=20)

    def close_monitor(self, streams):
        self.monitor_threads.append(threading.get_ident())
        if self.fail == 'monitor_close':
            raise RuntimeError('fake monitor close failure')
        for stream in streams:
            stream.closed, stream.active = True, False
        self.order.append('monitor_close')

    def pump(self):
        if self.yield_seconds:
            time.sleep(self.yield_seconds)
        if self.monitor is not None and self.monitor.active:
            rendered = np.empty((960, 2), np.float32)
            self.monitor_callback(rendered, 960, {}, False)
            self.monitor_pcm.append(rendered.copy())
        if self.position >= self.blocks:
            self.cancel.set()
            return
        audio = (np.sin((np.arange(960) + self.position*960)*2*np.pi*220/48000)*.05
                 if self.tone else np.full(960, 4e-6 if self.near_silent else .1))
        self.callback(audio.astype(np.float32)[:, None], 960, {}, False)
        self.position += 1


class XvcLiveTests(unittest.TestCase):
    def config(self, **kwargs):
        return live.LiveConfig(input_key='explicit-input', sink_spec=dict(kind='test-only'), **kwargs)

    def run_fake(self, backend, cancellation=None):
        backend.cancel = cancellation or threading.Event()
        events = []
        session = live.LiveSession(self.config(), backend=backend, cancellation=backend.cancel,
                                   emit=lambda event, **data: events.append(dict(event=event, **data)))
        report = session.run()
        return report, events

    def test_private_reference_id_is_resolved_at_start_without_disclosing_its_path(self):
        identifier = 'local_' + 'b'*32
        backend = FakeBackend()
        backend.cancel = threading.Event()
        config = self.config(reference_id=identifier, hum_filter='auto')
        reference = Path('private/recording.wav')
        with mock.patch('voice_studio.personal_voices.load_reference', return_value=reference) as lookup:
            session = live.LiveSession(config,backend=backend,cancellation=backend.cancel,emit=lambda *a,**k:None)
            report = session.run()
        self.assertEqual(report['status'],'stopped')
        self.assertEqual(backend.assert_reference,str(reference))
        lookup.assert_called_once_with(identifier)
        self.assertNotIn('recording.wav',json.dumps(report))
        for value in ('../recording.wav','free_male','c:/xx.wav',False):
            with self.assertRaises(ValueError):
                self.config(reference_id=value).validate()
        with self.assertRaises(ValueError):
            self.config(hum_filter='unsupported').validate()

    def test_standard_output_requires_a_verified_pair_and_explicit_monitor_checks(self):
        from voice_studio.xvc_output import output_plan, normalize_output
        for shape in ({'kind':'paired-wasapi','output_key':''},
                      {'kind':'monitor-only','output_key':'out','device':9},
                      {'kind':'paired-wasapi','output_key':'a\\b\n'}):
            with self.assertRaises(ValueError):
                normalize_output(shape)
        spec = {'kind':'paired-wasapi','output_key':'virtual'}
        device = {'key':'virtual','index':2,'max_output_channels':2,'family':'vbcable'}
        with mock.patch('voice_studio.runtime.choose_device',return_value=device), \
             mock.patch('voice_studio.audio_inventory.require_virtual_output_pair',
                        return_value={'capture_endpoint_id':'paired'}) as pair:
            plan = output_plan(spec, [device])
            pair.assert_called_once_with(device)
        self.assertEqual(plan['capture_endpoint_id'],'paired')
        self.assertEqual(plan['device_index'],2)
        with mock.patch('voice_studio.runtime.choose_device',return_value=device):
            with self.assertRaises(ValueError):
                output_plan(dict(kind='monitor-only',output_key='virtual'),[device])
            with self.assertRaises(ValueError):
                output_plan(spec,[device])

    def test_wasapi_output_sends_stereo_converted_only_with_bounded_queue_and_stop(self):
        from voice_studio.xvc_output import WasapiOutput
        backend = mock.Mock()
        backend.open_monitor.return_value = ([mock.Mock(active=True)],{})
        cancel = threading.Event()
        sink = WasapiOutput(backend, {'device_index':9,'kind':'paired-wasapi'}, cancel)
        with mock.patch('sounddevice.WasapiSettings',return_value=None):
            sink.start()
        callback = backend.open_monitor.call_args.args[1]
        data = np.linspace(-.07,.1,live.OUTPUT_FRAMES,dtype='float32')
        self.assertTrue(sink.produce(data))
        frames = np.zeros((live.OUTPUT_FRAMES+1920,2),np.float32)
        callback(frames,len(frames),None,None)
        np.testing.assert_array_equal(frames[:,0],frames[:,1])
        np.testing.assert_allclose(frames[-4800:,0],data[-4800:])
        self.assertFalse(sink.snapshot()['delivery_verified'])
        cancel.set()
        self.assertFalse(sink.produce(data))
        sink.close()
        backend.close_monitor.assert_called_once()

    def test_probe_does_not_construct_model_sink_or_capture(self):
        backend = FakeBackend()
        events = []
        code = live.main(['--probe'], backend=backend,
                         emit=lambda event, **data: events.append(dict(event=event, **data)))
        self.assertEqual(code, 0)
        self.assertEqual(backend.order, ['probe'])
        self.assertEqual(events[0]['state'], 'probe')

    def test_utf8_configuration_works_with_real_stream_contract_and_stringio(self):
        class Configurable:
            options = None
            def reconfigure(self, **kwargs):
                self.options = kwargs
        stream = Configurable()
        live.configure_stdio([stream, io.StringIO()])
        self.assertEqual(stream.options, dict(encoding='utf-8', errors='replace'))

    def test_explicit_route_parameters_are_required_before_backend_use(self):
        backend = FakeBackend()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            live.main([], backend=backend)
        self.assertEqual(backend.order, [])

    def test_invalid_route_never_loads_model_or_opens_input(self):
        backend = FakeBackend(fail='route')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertNotIn('load_engine', backend.order)
        self.assertNotIn('open_capture', backend.order)

    def test_missing_model_never_opens_input_or_sink(self):
        backend = FakeBackend(fail='assets')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertNotIn('make_sink', backend.order)
        self.assertNotIn('open_capture', backend.order)

    def test_cancel_during_loading_closes_model_without_opening_devices(self):
        backend = FakeBackend(fail='cancel_load')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'stopped')
        self.assertTrue(backend.engine.closed)
        self.assertNotIn('make_sink', backend.order)
        self.assertNotIn('open_capture', backend.order)

    def test_sink_failure_closes_it_and_engine_before_any_input(self):
        backend = FakeBackend(fail='sink_start')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertTrue(backend.sink.closed and backend.engine.closed)
        self.assertNotIn('open_capture', backend.order)

    def test_capture_failure_still_closes_sink_and_engine(self):
        backend = FakeBackend(fail='capture')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertTrue(backend.sink.closed and backend.engine.closed)

    def test_three_completed_warmups_happen_before_audio_and_are_not_live_counts(self):
        backend = FakeBackend()
        report, _ = self.run_fake(backend)
        self.assertTrue(report['warmup']['completed'])
        self.assertEqual(len(report['warmup']['completed_window_ms']), 3)
        self.assertEqual(backend.engine.calls, report['completed_windows'] + 3)

    def test_invalid_warmup_never_opens_sink_or_input_and_closes_engine(self):
        backend = FakeBackend(fail='warmup')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertNotIn('make_sink', backend.order)
        self.assertNotIn('open_capture', backend.order)
        self.assertTrue(backend.engine.closed)

    def test_broken_telemetry_cannot_bypass_resource_cleanup(self):
        for failure in ['sink_snapshot', 'engine_snapshot']:
            with self.subTest(failure=failure):
                backend = FakeBackend(fail=failure)
                report, _ = self.run_fake(backend)
                self.assertEqual(report['status'], 'error')
                self.assertTrue(backend.capture.closed and backend.sink.closed and backend.engine.closed)

    def test_a_close_failure_does_not_skip_remaining_cleanup(self):
        for failure in ['sink_close', 'capture_close']:
            with self.subTest(failure=failure):
                backend = FakeBackend(fail=failure)
                report, _ = self.run_fake(backend)
                self.assertEqual(report['status'], 'error')
                self.assertFalse(report['cleanup_complete'])
                self.assertTrue(backend.capture.closed and backend.sink.closed and backend.engine.closed)

    def test_callback_pool_overflow_during_conversion_stops_before_feed_publication(self):
        backend = FakeBackend()
        def overflow():
            for _ in range(40):
                backend.callback(np.ones((960, 1), np.float32), 960, {}, False)
        backend.during_convert = overflow
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertGreater(report['capture_dropped'], 0)
        self.assertEqual(backend.sink.packets, [])

    def test_real_soxr_variable_lengths_are_reblocked_and_delay_units_reported(self):
        backend = FakeBackend()
        report, events = self.run_fake(backend)
        self.assertEqual(report['status'], 'stopped')
        self.assertTrue(backend.sink.packets)
        self.assertTrue(all(x.shape == (5760,) and x.dtype == np.float32 for x in backend.sink.packets))
        self.assertTrue(all(np.isfinite(x).all() for x in backend.sink.packets))
        self.assertTrue(report['windows_defaults_unchanged'])
        self.assertFalse(report['end_to_end_latency_measured'])
        for name, rate in [('input', 16000), ('output', 48000)]:
            stats = report['resampling'][name]
            self.assertGreater(stats['maximum_delay_output_samples'], 0)
            self.assertAlmostEqual(stats['maximum_delay_ms'],
                                   stats['maximum_delay_output_samples']/rate*1000)
        self.assertTrue(backend.capture.closed and backend.sink.closed and backend.engine.closed)
        self.assertEqual(events[-1]['event'], 'stopped')
        self.assertTrue(events[-1]['cleanup_complete'])

    def test_single_480_frame_feed_underrun_warns_without_stopping_or_hiding_counter(self):
        backend = FakeBackend()
        backend.feed_overrides = dict(health_underruns=1, health_underrun_frames=480)
        report, events = self.run_fake(backend)
        self.assertEqual(report['status'], 'stopped')
        self.assertGreater(report['submitted_frames'], 0)
        self.assertEqual(report['audio_sink']['health_underrun_frames'], 480)
        self.assertEqual(report['audio_sink']['health_underruns'], 1)
        self.assertEqual(sum(x['event'] == 'warning' for x in events), 1)

    def test_feed_budget_exhaustion_and_hard_drop_still_stop_session(self):
        for values in [dict(health_underrun_frames=5760, health_underruns=1), dict(health_dropped=1)]:
            backend = FakeBackend()
            backend.feed_overrides = values
            report, _ = self.run_fake(backend)
            self.assertEqual(report['status'], 'error')
            self.assertEqual(report['submitted_frames'], 0)

    def test_feed_budget_exhausted_during_conversion_prevents_result_publication(self):
        backend = FakeBackend()
        backend.during_convert = lambda: backend.feed_overrides.update(
            health_underruns=1, health_underrun_frames=5760)
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertEqual(backend.sink.packets, [])

    def test_ten_seconds_of_20ms_real_soxr_packets_do_not_overflow_core(self):
        backend = FakeBackend(blocks=500)
        backend.identity = backend.tone = True
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(report['input_frames'], 480000)
        self.assertEqual(report['stream']['overflow_events'], 0)
        self.assertEqual(report['capture_dropped'], 0)
        self.assertLessEqual(report['maximum_core_pending_samples'], 5760)
        self.assertGreater(report['resampling']['input']['maximum_output_chunk_samples'], 320)
        self.assertTrue(all(x.shape == (5760,) for x in backend.sink.packets))

    def test_levels_are_measured_from_capture_and_actual_feed_pcm(self):
        backend = FakeBackend()
        report, _ = self.run_fake(backend)
        self.assertTrue(report['levels_available'])
        self.assertAlmostEqual(report['input_level'], .1, places=5)
        expected = float(np.max(np.abs(backend.sink.packets[-1])))
        self.assertEqual(report['output_level'], expected)

    def test_near_digital_silence_still_runs_model_but_cannot_publish_hallucination(self):
        backend = FakeBackend()
        backend.near_silent = True
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'stopped')
        self.assertGreater(report['completed_windows'], 0)
        self.assertEqual(backend.engine.calls, report['completed_windows'] + 3)
        self.assertTrue(backend.sink.packets)
        for packet in backend.sink.packets:
            np.testing.assert_array_equal(packet, 0)
        self.assertGreater(report['silence_guard']['suppressed_samples'], 0)
        self.assertEqual(report['post_stop_silence_guard']['gain'], 0)
        self.assertEqual(report['post_stop_silence_guard']['hold_remaining_samples'], 0)

    def test_stage_peaks_are_cumulative_and_distinguish_raw_model_from_gated_feed(self):
        backend = FakeBackend()
        backend.near_silent = True
        report, _ = self.run_fake(backend)
        peaks = report['signal_peak_max']
        self.assertAlmostEqual(peaks['capture_mono'], 4e-6, places=10)
        self.assertAlmostEqual(peaks['raw_model_full_window'], .1, places=7)
        self.assertAlmostEqual(peaks['overlapped_model_hop'], .1, places=7)
        for key in ['gated_hop', 'resampled_output', 'submitted_feed']:
            self.assertEqual(peaks[key], 0)
        self.assertFalse(report['end_to_end_latency_measured'])

    def test_monitor_bad_initial_key_warns_before_microphone_and_feed_continues(self):
        backend = FakeBackend()
        backend.cancel = threading.Event()
        events = []
        session = live.LiveSession(self.config(monitor_key='bad-output'), backend=backend,
            cancellation=backend.cancel, emit=lambda event, **data: events.append(dict(event=event, **data)))
        report = session.run()
        self.assertEqual(report['status'], 'stopped')
        self.assertLess(backend.order.index('monitor_preflight'), backend.order.index('open_capture'))
        self.assertNotIn('monitor_open', backend.order)
        self.assertGreater(report['submitted_frames'], 0)
        self.assertTrue(any(x['event'] == 'monitor' and x['state'] == 'failed' for x in events))

    def test_same_processed_stream_reaches_feed_and_optional_monitor_without_extra_model_calls(self):
        backend = FakeBackend(blocks=120)
        backend.yield_seconds = .001
        backend.cancel = threading.Event()
        session = live.LiveSession(self.config(monitor_key='physical-headphones'), backend=backend,
            cancellation=backend.cancel, emit=lambda *args, **kwargs: None)
        report = session.run()
        self.assertEqual(report['status'], 'stopped')
        self.assertGreater(report['monitor']['published_frames'], 0)
        self.assertGreater(report['submitted_frames'], 0)
        self.assertEqual(backend.engine.calls, report['completed_windows']+3)
        heard = np.concatenate(backend.monitor_pcm)
        self.assertTrue(np.isfinite(heard).all())
        self.assertGreater(float(np.max(np.abs(heard))), .09)
        np.testing.assert_array_equal(heard[:, 0], heard[:, 1])
        self.assertTrue(backend.monitor.closed)
        self.assertTrue(report['post_stop_monitor']['cleanup_complete'])

    def test_monitor_output_metadata_rejects_virtual_unresolved_capture_and_loopback(self):
        valid = dict(index=9, key='headphones', classification='physical', identity_status='resolved',
            hostapi_name='Windows WASAPI', endpoint_flow=0, endpoint_state=1,
            endpoint_loopback=None, endpoint_id='physical-output')
        live.validate_monitor_device(valid)
        for changes in [dict(classification='virtual'), dict(identity_status='unresolved'),
                        dict(endpoint_flow=1), dict(endpoint_loopback=True), dict(endpoint_state=2)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                live.validate_monitor_device(dict(valid, **changes))

    def test_monitor_json_control_only_enqueues_and_stop_eof_remain_supported(self):
        keys, stops = [], []
        live.watch_control(io.StringIO('{"command":"monitor","output_key":"headphones"}\n'
                                      '{"command":"monitor","output_key":""}\nstop\n'),
                           stops.append, keys.append)
        self.assertEqual(keys, ['headphones', ''])
        self.assertEqual(stops, ['stdin_stop'])

    def test_input_metadata_requires_exact_physical_active_wasapi_capture(self):
        valid = dict(index=8, classification='physical', identity_status='resolved',
            hostapi_name='Windows WASAPI', endpoint_flow=1, endpoint_state=1,
            endpoint_loopback=False, endpoint_id='physical-mic')
        sink = dict(capture_endpoint_id='native-feed')
        live.validate_input_device(valid, sink)
        for key, value in [('classification', 'virtual'), ('identity_status', 'unresolved'),
            ('endpoint_loopback', True), ('endpoint_flow', 0), ('endpoint_flow', True),
            ('endpoint_state', 2), ('index', -1), ('endpoint_id', 'native-feed')]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                live.validate_input_device(dict(valid, **{key: value}), sink)

    def test_verified_physical_capture_allows_unknown_optional_loopback_api(self):
        device = dict(index=8, classification='physical', identity_status='resolved',
            hostapi_name='Windows WASAPI', endpoint_flow=1, endpoint_state=1,
            endpoint_loopback=None, endpoint_id='exact-usb-microphone-id')
        live.validate_input_device(device, dict(capture_endpoint_id='native-feed'))
        for changes in [dict(endpoint_loopback=True), dict(endpoint_flow=0),
                        dict(identity_status='unresolved'), dict(classification='unknown')]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                live.validate_input_device(dict(device, **changes), dict(capture_endpoint_id='native-feed'))

    def test_capture_fault_during_model_call_prevents_pending_audio_publication(self):
        backend = FakeBackend()
        backend.during_convert = lambda: backend.callback(np.ones((960, 1), np.float32), 960, {}, True)
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertEqual(backend.sink.packets, [])
        self.assertTrue(backend.capture.closed and backend.sink.closed and backend.engine.closed)

    def test_cancellation_during_conversion_discards_result_and_does_not_flush_tail(self):
        backend = FakeBackend()
        backend.during_convert = lambda: backend.cancel.set()
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(backend.sink.packets, [])
        self.assertGreater(report['output_fifo_discarded_at_stop'], 0)

    def test_nonfinite_model_result_never_publishes_input_or_fake_silence(self):
        backend = FakeBackend(fail='model_output')
        report, _ = self.run_fake(backend)
        self.assertEqual(report['status'], 'error')
        self.assertEqual(backend.sink.packets, [])

    def test_output_fifo_is_bounded_and_preserves_exact_sample_order(self):
        fifo = live.OutputFifo()
        fifo.push(np.arange(4404, dtype=np.float32))
        self.assertIsNone(fifo.pop())
        fifo.push(np.arange(4404, 10276, dtype=np.float32))
        np.testing.assert_array_equal(fifo.pop(), np.arange(5760, dtype=np.float32))
        self.assertEqual(fifo.pending_samples, 4516)
        with self.assertRaises(RuntimeError):
            fifo.push(np.zeros(fifo.capacity, dtype=np.float32))
        fifo.clear()
        self.assertEqual(fifo.pending_samples, 0)

    def test_optional_stdin_control_accepts_stop_and_eof(self):
        for text in ['', 'stop\n', 'ignored\nstop\n']:
            reasons = []
            live.watch_control(io.StringIO(text), reasons.append)
            self.assertEqual(reasons, ['stdin_eof' if not text else 'stdin_stop'])

    def test_control_pipe_read_failure_also_requests_orderly_stop(self):
        class BrokenControl:
            def readline(self):
                raise OSError('fake closed pipe')
        reasons = []
        live.watch_control(BrokenControl(), reasons.append)
        self.assertEqual(reasons, ['stdin_error'])

    def test_model_debug_logs_do_not_break_jsonl_events(self):
        backend = FakeBackend()
        backend.cancel = threading.Event()
        backend.during_convert = lambda: print('MODEL DIAGNOSTIC ONLY')
        stdout, stderr = io.StringIO(), io.StringIO()
        def emit(event, **data):
            print(json.dumps(dict(event=event, **data)))
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            session = live.LiveSession(self.config(), backend=backend,
                                      cancellation=backend.cancel, emit=emit)
            report = session.run()
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(events[-1]['event'], 'stopped')
        self.assertIn('MODEL DIAGNOSTIC ONLY', stderr.getvalue())
        self.assertNotIn('MODEL DIAGNOSTIC ONLY', stdout.getvalue())


class FeedContinuityTests(unittest.TestCase):
    def setUp(self):
        self.guard = live.FeedContinuityGuard()

    def health(self, frames=0, episodes=0, **changes):
        result = dict(health_dropped=0, health_underruns=episodes, health_underrun_frames=frames,
                      driver_dropped_stale_frames=0, driver_rejected_overflow_frames=0,
                      delivery_status='unverified_capture_running')
        result.update(changes)
        return result

    def test_one_10ms_episode_only_warns_and_identical_reads_are_not_counted_twice(self):
        self.assertIsNone(self.guard.observe(self.health(), 0.))
        warning = self.guard.observe(self.health(480, 1), 1.)
        self.assertEqual(warning['underrun_delta_frames'], 480)
        self.assertIsNone(self.guard.observe(self.health(480, 1), 2.))
        self.assertEqual(self.guard.snapshot()['rolling_underrun_frames'], 480)
        self.assertEqual(self.guard.snapshot()['warning_events'], 1)

    def test_positive_frame_deltas_accumulate_to_one_hop_and_stop(self):
        self.guard.observe(self.health(2880, 1), 1.)
        self.guard.observe(self.health(5280, 2), 2.)
        with self.assertRaises(RuntimeError):
            self.guard.observe(self.health(5760, 3), 3.)

    def test_deltas_older_than_five_seconds_leave_budget_without_resetting_counters(self):
        self.guard.observe(self.health(5280, 1), 1.)
        self.guard.observe(self.health(5760, 2), 6.001)
        self.assertEqual(self.guard.snapshot()['rolling_underrun_frames'], 480)
        self.assertEqual(self.guard.snapshot()['last_counters']['health_underrun_frames'], 5760)

    def test_episode_count_never_substitutes_for_frame_budget(self):
        self.assertIsNone(self.guard.observe(self.health(0, 1000000), 1.))
        self.assertEqual(self.guard.snapshot()['rolling_underrun_frames'], 0)

    def test_driver_overflow_can_be_pending_only_before_its_first_stats(self):
        self.guard.observe(self.health(driver_rejected_overflow_frames=None, stats_queries=0), 0.)
        self.assertTrue(self.guard.snapshot()['driver_overflow_stats_pending'])
        self.guard.observe(self.health(stats_queries=1), 1.)
        self.assertFalse(self.guard.snapshot()['driver_overflow_stats_pending'])
        with self.assertRaises(RuntimeError):
            self.guard.observe(self.health(driver_rejected_overflow_frames=None, stats_queries=1), 2.)

    def test_normalized_drop_and_positive_raw_delta_during_active_capture_are_hard_faults(self):
        with self.assertRaises(RuntimeError):
            self.guard.observe(self.health(health_dropped=1), 1.)
        for key in ['driver_dropped_stale_frames', 'driver_rejected_overflow_frames']:
            guard = live.FeedContinuityGuard()
            guard.observe(self.health(), 0.)
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                guard.observe(self.health(**{key: 1}), 1.)

    def test_waiting_raw_growth_and_first_active_baseline_do_not_claim_live_drops(self):
        for key in ['driver_dropped_stale_frames', 'driver_rejected_overflow_frames']:
            guard = live.FeedContinuityGuard()
            self.assertIsNone(guard.observe(self.health(**{key: 10},
                delivery_status='unverified_waiting_capture_consumer'), 0.))
            self.assertIsNone(guard.observe(self.health(**{key: 20},
                delivery_status='unverified_waiting_capture_consumer'), 1.))
            self.assertIsNone(guard.observe(self.health(**{key: 30}), 2.))
            self.assertIsNone(guard.observe(self.health(**{key: 30}), 3.))
            with self.assertRaises(RuntimeError):
                guard.observe(self.health(**{key: 31}), 4.)

    def test_first_active_snapshot_only_establishes_raw_counter_baseline(self):
        self.assertIsNone(self.guard.observe(self.health(driver_rejected_overflow_frames=100), 0.))
        self.assertIsNone(self.guard.observe(self.health(driver_rejected_overflow_frames=100), 1.))

    def test_illegal_or_regressing_counters_stop_instead_of_resetting_budget(self):
        for key in ['health_dropped', 'health_underruns', 'health_underrun_frames',
                    'driver_dropped_stale_frames', 'driver_rejected_overflow_frames']:
            for value in [-1, True, 1.5, None]:
                with self.subTest(key=key, value=value), self.assertRaises(RuntimeError):
                    live.FeedContinuityGuard().observe(self.health(**{key: value}), 1.)
        self.guard.observe(self.health(480, 2), 1.)
        with self.assertRaises(RuntimeError):
            self.guard.observe(self.health(479, 2), 2.)
        with self.assertRaises(RuntimeError):
            self.guard.observe(self.health(480, 1), 2.)


class ProcessedMonitorTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.events = []
        self.monitor = live.ProcessedMonitor(self.backend, threading.Event(),
            lambda event, **data: self.events.append(dict(event=event, **data)))
        self.addCleanup(lambda: self.monitor.stop())

    def wait_for(self, predicate, message='monitor worker did not settle'):
        deadline = time.monotonic()+2
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.002)
        self.fail(message)

    def open(self):
        self.monitor.start()
        self.monitor.request('physical-headphones')
        self.wait_for(lambda: self.monitor.snapshot()['enabled'])

    def test_dynamic_open_and_repeated_disable_ack_run_outside_control_thread(self):
        caller = threading.get_ident()
        self.open()
        self.assertTrue(all(value != caller for value in self.backend.monitor_threads))
        self.monitor.request('')
        self.wait_for(lambda: any(x['state'] == 'disabled' for x in self.events))
        count = len(self.events)
        self.monitor.request('')
        self.wait_for(lambda: len(self.events) > count)
        self.assertEqual(self.events[-1]['state'], 'disabled')
        self.assertTrue(self.backend.monitor.closed)

    def test_disconnect_closes_monitor_and_does_not_cancel_feed(self):
        self.open()
        self.backend.monitor.active = False
        self.wait_for(lambda: self.monitor.snapshot()['state'] == 'disconnected')
        self.assertTrue(self.backend.monitor.closed)
        self.assertFalse(self.monitor.cancel.is_set())
        self.assertFalse(self.monitor.snapshot()['enabled'])

    def test_pool_backpressure_closes_and_clears_old_monitor_pcm(self):
        self.open()
        for value in [.1, .2, .3]:
            before = self.monitor.snapshot()['published_frames']
            self.monitor.submit(np.full(5760, value, np.float32))
            self.wait_for(lambda: self.monitor.snapshot()['published_frames'] > before
                          or self.monitor.snapshot()['state'] == 'failed')
        self.wait_for(lambda: self.monitor.snapshot()['state'] == 'failed')
        self.assertGreater(self.monitor.snapshot()['dropped_blocks'], 0)
        self.assertEqual(self.monitor.snapshot()['pending_frames'], 0)
        rendered = np.ones((960, 2), np.float32)
        self.backend.monitor_callback(rendered, 960, {}, False)
        np.testing.assert_array_equal(rendered, 0)
        self.assertFalse(self.monitor.cancel.is_set())

    def test_monitor_open_failure_ack_is_optional_and_worker_closes_cleanly(self):
        self.backend.fail = 'monitor_open'
        self.monitor.start()
        self.monitor.request('physical-headphones')
        self.wait_for(lambda: self.monitor.snapshot()['state'] == 'failed')
        self.assertFalse(self.monitor.cancel.is_set())
        self.assertTrue(self.monitor.stop()['cleanup_complete'])

    def test_partial_open_cleanup_uncertainty_cannot_claim_closed_or_open_replacement(self):
        self.backend.fail = 'monitor_open_cleanup'
        self.monitor.start()
        self.monitor.request('physical-headphones')
        self.wait_for(lambda: self.monitor.snapshot()['state'] == 'failed')
        count = self.backend.order.count('monitor_open')
        self.monitor.request('different-physical-headphones')
        self.wait_for(lambda: len(self.events) >= 2)
        self.assertEqual(self.backend.order.count('monitor_open'), count)
        self.assertFalse(self.monitor.stop()['cleanup_complete'])
        self.assertFalse(self.monitor.cancel.is_set())

    def test_close_failure_mutes_callback_without_clearing_a_live_pool(self):
        self.open()
        self.backend.fail = 'monitor_close'
        self.monitor.request('')
        self.wait_for(lambda: self.monitor.snapshot()['state'] == 'failed')
        rendered = np.ones((960, 2), np.float32)
        self.backend.monitor_callback(rendered, 960, {}, False)
        np.testing.assert_array_equal(rendered, 0)
        self.assertFalse(self.monitor.stop()['cleanup_complete'])
        self.assertFalse(self.monitor.cancel.is_set())

    def test_disable_counts_unplayed_partial_block_and_never_replays_it(self):
        self.open()
        self.monitor.submit(np.full(5760, .2, np.float32))
        self.wait_for(lambda: self.monitor.snapshot()['published_frames'] == 5760)
        rendered = np.empty((960, 2), np.float32)
        self.backend.monitor_callback(rendered, 960, {}, False)
        # Only the initial 40-ms reserve has begun; all 5760 PCM frames remain.
        self.monitor.request('')
        self.wait_for(lambda: self.monitor.snapshot()['state'] == 'disabled')
        self.assertEqual(self.monitor.snapshot()['discarded_frames'], 5760)
        self.backend.monitor_callback(rendered, 960, {}, False)
        np.testing.assert_array_equal(rendered, 0)

    def test_disable_during_blocked_open_never_publishes_stale_running_ack(self):
        entered, release = threading.Event(), threading.Event()
        self.backend.monitor_open_entered, self.backend.monitor_open_release = entered, release
        self.monitor.start()
        self.monitor.request('physical-headphones')
        self.assertTrue(entered.wait(1))
        self.monitor.request('')
        release.set()
        self.wait_for(lambda: any(x['state'] == 'disabled' for x in self.events))
        self.assertFalse(any(x['state'] == 'running' for x in self.events))
        self.assertTrue(self.backend.monitor.closed)
        self.assertFalse(self.monitor.snapshot()['enabled'])

    def test_mta_context_enter_open_close_exit_have_the_same_lifecycle_owner(self):
        self.open()
        report = self.monitor.stop()
        self.assertIn('monitor_context_enter', self.backend.order)
        self.assertIn('monitor_context_exit', self.backend.order)
        self.assertLess(self.backend.order.index('monitor_context_enter'), self.backend.order.index('monitor_open'))
        self.assertLess(self.backend.order.index('monitor_close'), self.backend.order.index('monitor_context_exit'))
        owners = self.backend.monitor_context_threads + self.backend.monitor_threads
        self.assertEqual(len(set(owners)), 1)
        self.assertNotEqual(owners[0], threading.get_ident())
        self.assertTrue(report['thread_context']['released'])

    def test_mta_initialization_failure_does_not_open_output_or_cancel_feed(self):
        self.backend.fail = 'monitor_com'
        self.monitor.start()
        self.monitor.request('physical-headphones')
        self.wait_for(lambda: self.monitor.snapshot()['state'] != 'disabled')
        self.assertEqual(self.monitor.snapshot()['state'], 'failed')
        self.assertNotIn('monitor_open', self.backend.order)
        self.assertNotIn('monitor_context_exit', self.backend.order)
        self.assertFalse(self.monitor.cancel.is_set())

    def test_close_failure_prevents_com_release_and_reports_uncertain_cleanup(self):
        self.open()
        self.backend.fail = 'monitor_close'
        report = self.monitor.stop()
        self.assertFalse(report['cleanup_complete'])
        self.assertFalse(report['thread_context']['released'])


class RealMonitorContextTests(unittest.TestCase):
    def test_success_and_s_false_release_only_the_owned_init_after_body(self):
        import ctypes
        for result in [0, 1]:
            ole = mock.Mock()
            ole.CoInitializeEx.return_value = result
            with mock.patch.object(live.sys, 'platform', 'win32'), mock.patch.object(ctypes, 'WinDLL', return_value=ole, create=True):
                with live.RealBackend().monitor_context() as state:
                    self.assertTrue(state['initialized'])
                    ole.CoUninitialize.assert_not_called()
                ole.CoUninitialize.assert_called_once_with()
                self.assertTrue(state['released'])

    def test_failed_hresult_never_uninitializes_someone_elses_apartment(self):
        import ctypes
        ole = mock.Mock()
        ole.CoInitializeEx.return_value = -2147417850  # RPC_E_CHANGED_MODE
        with mock.patch.object(live.sys, 'platform', 'win32'), mock.patch.object(ctypes, 'WinDLL', return_value=ole, create=True):
            with self.assertRaises(RuntimeError):
                with live.RealBackend().monitor_context():
                    self.fail('Initialization failure must not enter the output lifecycle')
        ole.CoUninitialize.assert_not_called()

    def test_open_stream_cleanup_uncertainty_never_releases_com_early(self):
        import ctypes
        ole = mock.Mock()
        ole.CoInitializeEx.return_value = 0
        with mock.patch.object(live.sys, 'platform', 'win32'), mock.patch.object(ctypes, 'WinDLL', return_value=ole, create=True):
            with live.RealBackend().monitor_context() as state:
                state['streams_closed'] = False
        ole.CoUninitialize.assert_not_called()
        self.assertFalse(state['released'])

    def test_non_windows_context_is_noop(self):
        import ctypes
        with mock.patch.object(live.sys, 'platform', 'linux'), mock.patch.object(ctypes, 'WinDLL', create=True) as load:
            with live.RealBackend().monitor_context() as state:
                self.assertFalse(state['initialized'])
        load.assert_not_called()


if __name__ == '__main__':
    unittest.main()
