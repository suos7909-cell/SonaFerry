"""One authorized bounded hardware integration check; stores numeric evidence only."""
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
import traceback
import shutil

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / 'docs/verification/device-scenes/live-after-restoration.json'
if '--run-live-capture' not in sys.argv:
    raise SystemExit('Pass --run-live-capture for the bounded microphone/virtual-capture check.')
sys.path.insert(0, str(ROOT / 'src'))
os.environ.pop('QT_QPA_PLATFORM', None)
os.environ.pop('QTWEBENGINE_CHROMIUM_FLAGS', None)
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
os.environ['HF_HUB_DISABLE_TELEMETRY'] = '1'
TEMP = tempfile.TemporaryDirectory(prefix='voxmod-end-to-end-')
ACTUAL_USER = Path(os.environ['LOCALAPPDATA']) / 'VoiceStudio'
for name in ('settings.json', 'audio-route-selection.json', 'preview-output.json'):
    if (ACTUAL_USER / name).exists():
        shutil.copy2(ACTUAL_USER / name, Path(TEMP.name) / name)
os.environ['VOICE_STUDIO_USER_DATA'] = TEMP.name

import numpy as np
import sounddevice as sd
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QApplication
from voice_studio.branding import configure_application
from voice_studio.audio_inventory import query_audio_devices
from voice_studio.ui import MainWindow
from voice_studio.domain import AudioSettings, SettingsStore

# Retain the actual chosen voice and verified virtual route in a separate profile.

app = QApplication([])
configure_application(app)
window = MainWindow(auto_probe=True)
window.resize(1180, 820)
window.show()
started = time.monotonic()
report = dict(test='After device scene roundtrip/restoration: original Nuomi/pitch0; CUDA13 FP32/history1.5; actual HTML Start/Stop and virtual capture readback',
              platform=app.platformName(), monitor=False, recording=False, network=False,
              states=[], errors=[], health=[], receiver=dict(frames=0, callbacks=0, finite_samples=0,
              nonfinite_samples=0, nonzero_samples=0, max_peak=0.0, status_count=0),
              audio_files_written=False)
phase = 'probe'
receiver = None
running_at = None
stopped_at = None
finished = False

def elapsed():
    return round(time.monotonic() - started, 3)

def callback(indata, frames, time_info, status):
    # Do not retain, transmit, or serialize indata. Only aggregate numeric health.
    stats = report['receiver']
    finite = np.isfinite(indata)
    stats['frames'] += int(frames)
    stats['callbacks'] += 1
    stats['finite_samples'] += int(np.count_nonzero(finite))
    stats['nonfinite_samples'] += int(finite.size - np.count_nonzero(finite))
    stats['nonzero_samples'] += int(np.count_nonzero(np.abs(indata[finite]) > 1e-7))
    if finite.any():
        stats['max_peak'] = max(stats['max_peak'], float(np.max(np.abs(indata[finite]))))
    stats['status_count'] += int(bool(status))

def event(data):
    global running_at
    if data.get('event') == 'state':
        report['states'].append(dict(seconds=elapsed(), state=data.get('state'), audio_sink=data.get('audio_sink')))
        if data.get('state') == 'running' and running_at is None:
            running_at = time.monotonic()
            report['running_seconds'] = elapsed()
    elif data.get('event') == 'error':
        report['errors'].append(data)
    elif data.get('event') == 'health':
        report['health'].append(dict(seconds=elapsed(), **data))

window.bridge.message.connect(event)
window.bridge.failed.connect(lambda value: report['errors'].append(dict(bridge=value)))

def close_receiver():
    global receiver
    if receiver is not None:
        try:
            receiver.stop()
        finally:
            receiver.close()
            receiver = None
        report['receiver']['closed_seconds'] = elapsed()

def finish(reason):
    global finished
    if finished:
        return
    finished = True
    timer.stop()
    report['finish_reason'] = reason
    report['elapsed_seconds'] = elapsed()
    try:
        window.stop()
        window.bridge.close()
    finally:
        close_receiver()
    report['worker_closed'] = window.bridge.process.state().name
    report['last_error'] = window.last_run_error
    report['js_errors'] = window.web_studio.page().errors
    log = Path(TEMP.name) / 'logs/worker-stderr.log'
    report['worker_stderr_tail'] = log.read_text(encoding='utf-8', errors='replace')[-6000:] if log.is_file() else ''
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    window.close()
    QTimer.singleShot(100, app.quit)

def tick():
    global phase, receiver, stopped_at
    try:
        if elapsed() > 70:
            finish('TIMEOUT')
            return
        if report['errors']:
            finish('ERROR')
            return
        if phase == 'probe' and window.probe_result and not window.probing and window.web_bridge.ready:
            assert app.platformName() == 'windows'
            assert window.settings.route_mode == 'independent'
            assert window.hostapi.currentText() == 'Windows WASAPI'
            inputs = [d for d in window.devices if d['name'] == '麦克风 (XIBERIA T10)'
                      and d.get('hostapi_name') == 'Windows WASAPI' and d.get('classification') == 'physical'
                      and window.selectable_input(d)]
            assert len(inputs) == 1, 'Expected one verified physical XIBERIA capture'
            index = window.mic.findData(inputs[0]['key'])
            assert index >= 0
            window.mic.setCurrentIndex(index)
            window.monitor.setCurrentIndex(window.monitor.findData(''))
            window.update_actions()
            capture = window.selected_feed_capture()
            assert capture is not None and window.feed_route_ready()
            assert window.audio_sink['kind'] == 'voxmod-audio-feed-v1'
            endpoint = capture.get('endpoint_id', capture.get('id'))
            assert endpoint == window.audio_sink['capture_endpoint_id']
            # Resolve the exact verified endpoint in this process before opening it.
            rows = query_audio_devices(refresh=True)
            matches = [d for d in rows if d.get('endpoint_id') == endpoint
                       and d.get('identity_status') == 'resolved' and d.get('endpoint_flow') == 1
                       and d.get('hostapi_name') == 'Windows WASAPI' and d.get('max_input_channels', 0) > 0
                       and d.get('endpoint_loopback') is not True]
            assert len(matches) == 1, 'No unique current PortAudio match for verified VoxMod capture'
            selected = matches[0]
            report.update(probe_devices=len(window.devices), input=inputs[0]['name'],
                          virtual_capture=selected['name'], capture_identity_status=selected['identity_status'],
                          capture_endpoint_id=endpoint, source_development=window.registry.select('cuda13', ['']).source_development)
            report['receiver'].update(device_index=int(selected['index']), sample_rate=48000,
                                      channels=min(2, int(selected['max_input_channels'])))
            window.web_bridge.push(force=True)
            report['before_quality'] = dict(component=window.settings.component, precision=window.settings.inference_precision,
                                           context=window.settings.extra_time, model=window.selected.id, pitch=window.settings.pitch,
                                           input_key=window.settings.input_key, monitor_key=window.settings.monitor_key)
            phase = 'quality'
        elif (phase == 'quality' and window.settings.component == 'cuda13'
              and window.settings.inference_precision == 'float32' and window.settings.extra_time == 1.5):
            assert window.settings.pitch == 0 and window.selected.id == 'rvc_1e06a35d8669464f72e4'
            assert window.settings.input_key == report['before_quality']['input_key']
            assert window.settings.monitor_key == report['before_quality']['monitor_key']
            assert window.monitor.currentData() == '' and not window.recording
            assert window.start_button.isEnabled()
            stats = report['receiver']
            receiver = sd.InputStream(device=stats['device_index'], samplerate=48000,
                                      channels=stats['channels'], dtype='float32', blocksize=480,
                                      callback=callback, extra_settings=sd.WasapiSettings(exclusive=False))
            receiver.start()
            stats['opened_seconds'] = elapsed()
            stats['active_before_start'] = bool(receiver.active)
            report.update(model=window.selected.id, pitch=window.settings.pitch,
                          component=window.settings.component, precision=window.settings.inference_precision,
                          block_time=window.settings.block_time, extra_time=window.settings.extra_time,
                          start_enabled=window.start_button.isEnabled(), visible=window.isVisible())
            window.web_bridge.push(force=True)
            phase = 'start'
            report['start_requested_seconds'] = elapsed()
            window.web_studio.page().runJavaScript("document.querySelector('[data-page-nav=work]').click(); setTimeout(()=>document.querySelector('[data-action=run]').click(),150)")
        elif phase == 'start' and running_at is not None and time.monotonic() - running_at >= 5.5:
            report['stop_requested_seconds'] = elapsed()
            stopped_at = time.monotonic()
            window.web_bridge.push(force=True)
            window.web_studio.page().runJavaScript("document.querySelector('[data-action=run]').click()")
            phase = 'stop'
        elif phase == 'stop' and not (window.running or window.loading or window.stopping or window.route_checking):
            assert report['receiver']['frames'] > 0
            assert report['receiver']['nonfinite_samples'] == 0
            assert report['receiver']['nonzero_samples'] > 0
            execution = report['health'][-1]['inference_execution']
            assert execution['runtime_component'] == 'cuda13'
            assert execution['configured_device'].startswith('cuda')
            assert execution['model_tensor_path_verified'] is True
            for model in ('hubert', 'synthesizer'):
                assert execution['models'][model]['dtypes'] == ['float32']
                assert all(device.startswith('cuda') for device in execution['models'][model]['devices'])
            finish('Start reached running; receiver obtained finite nonzero samples; bounded Stop completed')
        elif phase == 'stop' and time.monotonic() - stopped_at > 8:
            finish('STOP TIMEOUT')
    except BaseException:
        report['harness_error'] = traceback.format_exc()
        finish('HARNESS ERROR')

timer = QTimer()
timer.timeout.connect(tick)
timer.start(60)
try:
    code = app.exec()
finally:
    if not finished:
        finish('EVENT LOOP EXITED')
    close_receiver()
    # finish() already closed the live bridge. Delete its owner only after the
    # event loop returns, then never access its children again.
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    report['desktop_exit'] = locals().get('code')
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    TEMP.cleanup()
print(json.dumps({k: report[k] for k in ('finish_reason', 'elapsed_seconds', 'receiver', 'errors')}, ensure_ascii=False))
sys.exit(0 if report['finish_reason'].startswith('Start reached') and not report['errors'] else 1)
