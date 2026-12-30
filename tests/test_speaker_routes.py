"""Enrollment must cover library and X-VC, including their monitor taps."""
from pathlib import Path
import io
import json
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src'))


class RouteTests(unittest.TestCase):
    def test_old_worker_cannot_receive_unprotected_start(self):
        from voice_studio.bridge import WorkerBridge, QProcess
        bridge = SimpleNamespace(process=Mock(), state='idle', failed=Mock(), busy=Mock(),
                                  supports_speaker_focus=False, timeout=Mock(), _arm_timeout=Mock())
        bridge.process.state.return_value = QProcess.Running
        WorkerBridge.send(bridge, {'command':'start', 'speaker_focus':True})
        bridge.process.write.assert_not_called()
        bridge.failed.emit.assert_called_once()
        bridge.busy.emit.assert_called_with(False)
        self.assertEqual(bridge.state,'idle')
        bridge.supports_speaker_focus = True
        WorkerBridge.send(bridge, {'command':'start', 'speaker_focus':True})
        bridge.process.write.assert_called_once()

    def test_worker_requires_explicit_bool_and_advertises_support(self):
        from voice_studio import worker
        for bad in ('1', 1, {}, None):
            with self.assertRaises(ValueError):
                worker.Session({}, '', speaker_focus=bad)
        packets = [dict(command='start', settings={}, asset_root='memory', speaker_focus=True),
                   dict(command='exit')]
        session = SimpleNamespace(active=True, cancel=threading.Event(), settings=SimpleNamespace(index_rate=0),
                                  asset_root='memory', thread=Mock(ident=None))
        with patch.object(worker, 'Session', return_value=session) as call, patch.object(worker, 'prepare_engine'), \
                patch.object(worker, 'emit') as emitted, patch.object(sys,'stdout',io.StringIO()), \
                patch.object(sys,'stdin',io.StringIO(''.join(json.dumps(x)+'\n' for x in packets))):
            worker.main()
        ready = next(c for c in emitted.call_args_list if c.args[0]=='ready')
        self.assertIs(ready.kwargs['supports_speaker_focus'],True)
        self.assertIs(call.call_args.kwargs['speaker_focus'], True)

    def test_focus_hops_no_replay_or_leak(self):
        from voice_studio.speaker_focus import FocusHops
        class Focus:
            def process16(self, samples):
                self.mask = (samples > 0).astype('float32')
                return np.full_like(samples,.008)*self.mask
        focus = FocusHops(Focus())
        x = np.r_[np.ones(1920,'float32'),-np.ones(1920,'float32')]
        chunks = [focus.push(a) for a in np.split(x,[0,640,1574,2220,3090])]
        self.assertEqual(list(map(len,chunks)), [0,0,0,1920,0,1920])
        np.testing.assert_array_equal(np.concatenate(chunks)[1920:],np.zeros(1920))
        generated = np.ones(1920,'float32')
        np.testing.assert_array_equal(focus.protect(generated),np.ones(1920))
        np.testing.assert_array_equal(focus.protect(generated),np.zeros(1920))
        with self.assertRaises(RuntimeError):
            focus.protect(generated)
        with self.assertRaises(RuntimeError):
            focus.push(np.zeros(3840,'float32'))

    def run_xvc(self, focus):
        from test_xvc_live import FakeBackend, live
        backend = FakeBackend()
        backend.cancel = threading.Event()
        config = live.LiveConfig('explicit-input', dict(kind='test-only'), speaker_focus=True)
        events = []
        session = live.LiveSession(config, backend=backend, cancellation=backend.cancel,
            emit=lambda event, **data: events.append(dict(event=event, **data)))
        with patch('voice_studio.speaker_focus.open_focus', side_effect=focus):
            report = session.run()
        return backend,report,events

    def test_xvc_failure_before_open(self):
        backend, report, _ = self.run_xvc(ValueError('invalid enrollment'))
        self.assertTrue(report['errors'])
        self.assertNotIn('open_capture',backend.order)
        self.assertNotIn('make_sink',backend.order)

    def test_xvc_suppresses_audible_hallucinations_after_inference(self):
        class Silent:
            def process16(self, x):
                self.mask = np.zeros_like(x)
                return np.zeros_like(x)
            def reset(self): pass
            def snapshot(self): return {'enabled':True}
        backend, report, _ = self.run_xvc(lambda *args: Silent())
        self.assertFalse(report['errors'])
        self.assertTrue(report['speaker_focus']['enabled'])
        self.assertGreater(report['signal_peak_max']['raw_model_full_window'],0.)
        self.assertTrue(backend.sink.packets)
        self.assertFalse(np.any(np.concatenate(backend.sink.packets)))
        self.assertTrue(backend.capture.closed and backend.sink.closed and backend.engine.closed)
