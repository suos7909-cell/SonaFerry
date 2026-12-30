"""Real subprocess tests for the isolated X-VC JSONL bridge; no audio or GPU."""
import importlib.util
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from PySide6.QtCore import QCoreApplication, QEvent, QProcess
from PySide6.QtWidgets import QApplication

if importlib.util.find_spec('voice_studio.xvc_bridge'):
    from voice_studio.xvc_bridge import XvcBridge
else:
    XvcBridge = None


SINK = dict(kind='voxmod-audio-feed-v1', descriptor_id='voxmod-audio-feed-v1',
            capture_endpoint_id='explicit-feed-endpoint', hardware_group='sha256:' + 'a' * 64)
FIXTURE = r'''
import argparse, json, os, sys, time
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
sys.stdin.reconfigure(encoding='utf-8')
p=argparse.ArgumentParser()
p.add_argument('--input-key'); p.add_argument('--sink-json'); p.add_argument('--device-index')
p.add_argument('--control-stdin', action='store_true'); p.add_argument('--report')
p.add_argument('--monitor-key')
a=p.parse_args(); scenario=a.input_key
def emit(event, **kw):
    print(json.dumps(dict(event=event, **kw), ensure_ascii=False), flush=True)
emit('state', state='loading')
if scenario == 'progress':
    emit('progress', message='Checking explicit microphone and native Feed route')
    emit('progress', message='Validating complete checkpoint and loading fixed-reference CUDA engine')
    emit('progress', message='Completing three full model warmup windows before opening audio')
if scenario == 'crash':
    sys.stderr.buffer.write('模型异常'.encode()); sys.stderr.flush(); sys.exit(3)
if scenario == 'timeout':
    for i in range(300):
        emit('progress', message='still loading'); time.sleep(.02)
    sys.exit(9)
if scenario == 'error':
    emit('error', message='model failed', stage='loading_model')
    time.sleep(.2)
    emit('stopped', status='error', cleanup_complete=True)
    sys.exit(1)
if scenario == 'pollution':
    os.write(1, b'x'*150000 + b'\n[]\nnull\n{broken}\n')
data=(json.dumps(dict(event='progress',message='正在加载女声，设备已确认'), ensure_ascii=False)+'\n').encode()
split=data.index('女'.encode())+1
os.write(1,data[:split]); time.sleep(.03); os.write(1,data[split:])
if scenario == 'cancel_start':
    line=sys.stdin.readline()
emit('state', state='running', engine=dict(device='cuda:2',device_name='Fixture GPU'),
     observed_input=a.input_key, sink_payload=json.load(open(a.sink_json)), control=a.control_stdin,
     observed_monitor=a.monitor_key)
emit('health', engine=dict(last_completed_window_ms=37.5),
     completed_window_ms=dict(p95=41.2), audio_sink=dict(health_underruns=2))
if scenario == 'levels':
    emit('health', input_level=.15, output_level=.3, levels_available=True,
         engine=dict(last_completed_window_ms=32.1))
if scenario == 'ignore':
    time.sleep(30)
elif scenario == 'monitor':
    for line in sys.stdin:
        if line.strip() == 'stop': break
        command=json.loads(line)
        if command['command'] != 'monitor': raise ValueError('wrong command')
        key=command['output_key']
        emit('monitor', state='running' if key else 'disabled', output_key=key)
elif scenario == 'eof':
    sys.stdin.read()
elif scenario != 'cancel_start':
    line=sys.stdin.readline()
emit('stopped', status='stopped', cleanup_complete=True, stop_reason='fixture_control')
if scenario == 'hang_after_stopped':
    time.sleep(30)
time.sleep(.25)
'''


class XvcBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.assertIsNotNone(XvcBridge, 'The isolated XvcBridge has not been implemented')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.script = Path(self.temp.name) / 'fixture.py'
        self.script.write_text(FIXTURE, encoding='utf-8')
        self.bridge = XvcBridge(root=self.temp.name, python=sys.executable, script=self.script,
                                startup_timeout_ms=3000, stop_timeout_ms=1500)
        self.messages, self.failures, self.busies = [], [], []
        self.bridge.message.connect(self.messages.append)
        self.bridge.failed.connect(self.failures.append)
        self.bridge.busy.connect(self.busies.append)
        self.addCleanup(self.cleanup_bridge)

    def cleanup_bridge(self):
        # The fixture intentionally takes 250 ms to exit after "stopped".
        # Let normal sessions release their Windows working directory before
        # TemporaryDirectory cleanup. Forced-stop tests set their own budgets.
        self.assertTrue(self.bridge.close())
        self.assertEqual(self.bridge.process.state(), QProcess.NotRunning)
        self.bridge.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def wait(self, condition, seconds=4):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.app.processEvents()
            if condition():
                return
            time.sleep(.005)
        self.fail('Timed out waiting for subprocess state: ' + repr(self.messages[-4:]))

    def start(self, scenario='normal'):
        self.assertTrue(self.bridge.start(scenario, SINK, device_index=2))

    def running(self):
        return any(x.get('state') == 'running' for x in self.messages)

    def test_jsonl_unicode_split_and_explicit_arguments_reach_real_process(self):
        self.start('普通麦克风 🎤')
        self.wait(self.running)
        progress = next(x for x in self.messages if x.get('event') == 'progress' and '女声' in x.get('message', ''))
        self.assertEqual(progress['message'], '正在加载女声，设备已确认')
        event = next(x for x in self.messages if x.get('state') == 'running')
        self.assertEqual(event['observed_input'], '普通麦克风 🎤')
        self.assertEqual(event['sink_payload'], SINK)
        self.assertTrue(event['control'])
        self.assertEqual(event['device'], 'cuda:2')
        self.assertEqual(event['block_ms'], 120)
        self.assertEqual(self.busies, [True])
        self.assertTrue(self.bridge.active)

    def test_health_adapter_keeps_raw_evidence_and_marks_unmeasured_levels(self):
        self.start(); self.wait(lambda: any(x.get('event') == 'health' for x in self.messages))
        event = next(x for x in self.messages if x.get('event') == 'health')
        self.assertEqual(event['infer_ms'], 37.5)
        self.assertEqual(event['processing_timings']['p95_ms'], 41.2)
        self.assertEqual(event['underruns'], 2)
        self.assertEqual(event['input_level'], 0)
        self.assertEqual(event['output_level'], 0)
        self.assertIs(event['levels_available'], False)
        self.assertEqual(event['completed_window_ms'], {'p95': 41.2})

    def test_stdout_pollution_does_not_block_following_jsonl(self):
        self.start('pollution'); self.wait(self.running)
        self.assertFalse(self.failures)

    def test_real_cli_progress_is_shown_in_chinese_with_original_detail(self):
        self.start('progress'); self.wait(self.running)
        translated = [x for x in self.messages if x.get('detail')]
        self.assertEqual(len(translated), 3)
        self.assertEqual(translated[0]['message'], '正在检查设备与音频线路…')
        self.assertEqual(translated[1]['message'], '正在加载自然女声模型…')
        self.assertEqual(translated[2]['message'], '正在预热自然女声模型…')

    def test_actual_measured_levels_are_preserved(self):
        self.start('levels')
        self.wait(lambda: any(x.get('levels_available') is True for x in self.messages))
        event = next(x for x in self.messages if x.get('levels_available') is True)
        self.assertEqual(event['input_level'], .15)
        self.assertEqual(event['output_level'], .3)
        self.assertEqual(event['infer_ms'], 32.1)

    def test_duplicate_start_cannot_replace_or_fail_active_process(self):
        self.start(); self.wait(self.running)
        pid = self.bridge.process.processId()
        self.assertFalse(self.bridge.start('second', SINK))
        self.assertEqual(self.bridge.process.processId(), pid)
        self.assertFalse(self.failures)
        self.assertEqual(self.bridge.state, 'running')

    def test_monitor_startup_key_is_passed_without_changing_main_route(self):
        self.assertIn('monitor_key', inspect.signature(self.bridge.start).parameters)
        self.assertTrue(self.bridge.start('normal', SINK, device_index=2, monitor_key='耳机 🎧'))
        self.wait(self.running)
        event = next(x for x in self.messages if x.get('state') == 'running')
        self.assertEqual(event['observed_monitor'], '耳机 🎧')
        self.assertEqual(event['sink_payload'], SINK)

    def test_monitor_toggle_uses_json_commands_without_restarting_child(self):
        self.assertTrue(callable(getattr(self.bridge, 'set_monitor', None)), 'Runtime monitor command is missing')
        self.start('monitor'); self.wait(self.running)
        pid = self.bridge.process.processId()
        self.assertTrue(self.bridge.set_monitor('耳机 🎧'))
        self.wait(lambda: any(x.get('event') == 'monitor' and x.get('state') == 'running' for x in self.messages))
        ack = next(x for x in self.messages if x.get('event') == 'monitor')
        self.assertEqual(ack['output_key'], '耳机 🎧')
        self.assertTrue(self.bridge.set_monitor(''))
        self.wait(lambda: any(x.get('event') == 'monitor' and x.get('state') == 'disabled' for x in self.messages))
        self.assertEqual(self.bridge.process.processId(), pid)
        self.assertEqual(self.bridge.state, 'running')
        self.assertEqual(self.busies, [True])

    def test_monitor_rejects_invalid_keys_and_nonrunning_lifecycle(self):
        self.assertTrue(callable(getattr(self.bridge, 'set_monitor', None)), 'Runtime monitor command is missing')
        self.assertFalse(self.bridge.set_monitor('headphones'))
        self.start('cancel_start')
        self.assertFalse(self.bridge.set_monitor('headphones'))
        self.bridge.stop()
        self.assertFalse(self.bridge.set_monitor('headphones'))
        self.wait(lambda: not self.bridge.active)
        self.start('monitor'); self.wait(self.running)
        for key in [None, 2, 'bad\nkey', 'bad\x7fkey', 'x' * 4097]:
            with self.subTest(key=repr(key)[:35]):
                self.assertFalse(self.bridge.set_monitor(key))
        self.assertTrue(self.bridge.active)
        self.assertFalse(self.failures)

    def test_invalid_startup_monitor_fails_before_child_start(self):
        self.assertIn('monitor_key', inspect.signature(self.bridge.start).parameters)
        for key in ['bad\rkey', 'x' * 4097, 12]:
            with self.subTest(key=repr(key)[:35]):
                self.assertFalse(self.bridge.start('normal', SINK, monitor_key=key))
                self.assertFalse(self.bridge.active)
                self.assertEqual(self.bridge.process.state(), QProcess.NotRunning)

    def test_stop_waits_for_process_exit_before_idle_or_restart(self):
        self.start(); self.wait(self.running)
        self.assertTrue(self.bridge.stop())
        self.wait(lambda: any(x.get('event') == 'stopped' for x in self.messages))
        self.assertEqual(self.bridge.state, 'stopping')
        self.assertTrue(self.bridge.active)
        self.assertEqual(self.busies, [True])
        self.assertFalse(self.bridge.start('second', SINK))
        self.wait(lambda: not self.bridge.active)
        self.assertEqual(self.bridge.state, 'idle')
        self.assertEqual(self.busies, [True, False])
        self.assertFalse(self.failures)
        self.assertTrue(self.messages[-1]['cleanup_complete'])
        self.start(); self.wait(lambda: self.bridge.state == 'running')

    def test_cancel_during_start_suppresses_late_running(self):
        self.start('cancel_start')
        self.assertTrue(self.bridge.stop())
        self.assertEqual(self.bridge.state, 'stopping')
        self.wait(lambda: not self.bridge.active)
        self.assertFalse(self.running())
        self.assertFalse(self.failures)

    def test_stdin_eof_gracefully_stops_cli(self):
        self.start('eof'); self.wait(self.running)
        self.bridge.process.closeWriteChannel()
        self.wait(lambda: not self.bridge.active)
        stopped = next(x for x in self.messages if x.get('event') == 'stopped')
        self.assertEqual(stopped['stop_reason'], 'fixture_control')
        self.assertFalse(self.failures)

    def test_failed_to_start_releases_busy_once(self):
        self.bridge.python = Path(self.temp.name) / 'missing-python.exe'
        self.start()
        self.wait(lambda: bool(self.failures))
        self.assertFalse(self.bridge.active)
        self.assertEqual(self.bridge.state, 'idle')
        self.assertEqual(self.busies, [True, False])
        self.assertEqual(len(self.failures), 1)

    def test_error_waits_for_cleanup_and_finished_before_failed_signal(self):
        self.start('error')
        self.wait(lambda: any(x.get('event') == 'error' for x in self.messages))
        self.assertTrue(self.bridge.active)
        self.assertFalse(self.failures)
        self.wait(lambda: not self.bridge.active)
        self.assertEqual(len(self.failures), 1)
        self.assertIn('model failed', self.failures[0])

    def test_unexpected_exit_reports_stderr_and_missing_cleanup(self):
        self.start('crash'); self.wait(lambda: not self.bridge.active)
        self.assertEqual(len(self.failures), 1)
        self.assertIn('模型异常', self.failures[0])
        self.assertFalse(self.messages[-1]['cleanup_complete'])

    def test_startup_deadline_is_not_extended_by_progress(self):
        self.bridge.startup_timeout_ms = 150
        self.bridge.stop_timeout_ms = 100
        started = time.monotonic()
        self.start('timeout'); self.wait(lambda: not self.bridge.active, seconds=2)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(len(self.failures), 1)
        self.assertIn('超时', self.failures[0])

    def test_close_waits_for_graceful_cleanup(self):
        self.start(); self.wait(self.running)
        self.assertTrue(self.bridge.close(timeout_ms=1000))
        self.assertEqual(self.bridge.process.state(), QProcess.NotRunning)
        self.assertFalse(self.bridge.active)
        self.assertTrue(self.messages[-1]['cleanup_complete'])
        self.assertFalse(self.failures)

    def test_stopped_report_does_not_allow_an_unbounded_process_exit_wait(self):
        self.bridge.stop_timeout_ms = 100
        self.start('hang_after_stopped'); self.wait(self.running)
        # Simulate the CLI ending itself (duration limit/EOF) rather than bridge.stop.
        self.bridge.process.closeWriteChannel()
        self.wait(lambda: any(x.get('event') == 'stopped' for x in self.messages))
        self.assertTrue(self.bridge.active)
        self.wait(lambda: not self.bridge.active, seconds=1)
        self.assertFalse(self.messages[-1]['cleanup_complete'])

    def test_close_kills_unresponsive_process_and_records_unclean_exit(self):
        self.start('ignore'); self.wait(self.running)
        started = time.monotonic()
        self.assertTrue(self.bridge.close(timeout_ms=80))
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(self.bridge.process.state(), QProcess.NotRunning)
        self.assertFalse(self.messages[-1]['cleanup_complete'])

    def test_reject_invalid_input_before_process_start(self):
        for key, sink, index in [('', SINK, 0), ('mic', {}, 0), ('mic', SINK, -1), ('mic', SINK, True)]:
            with self.subTest(key=key, sink=sink, index=index):
                self.assertFalse(self.bridge.start(key, sink, index))
                self.assertFalse(self.bridge.active)
                self.assertEqual(self.bridge.process.state(), QProcess.NotRunning)
        self.assertEqual(len(self.failures), 4)


if __name__ == '__main__':
    unittest.main()
