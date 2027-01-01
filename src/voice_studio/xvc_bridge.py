"""Qt lifetime owner for the isolated, one-session X-VC JSONL CLI.

This module imports no inference/audio runtime. The child owns model validation,
CUDA and device I/O; it never receives the legacy ready/start worker protocol.
"""
from __future__ import annotations

import codecs
import json
import math
from pathlib import Path
import tempfile

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .domain import app_root, user_root
from .speaker_profile import FILTER_MODES
from .xvc_output import normalize_output


class XvcBridge(QObject):
    message = Signal(dict)
    failed = Signal(str)
    busy = Signal(bool)
    MAX_LINE = 1_048_576
    STDERR_TAIL = 16_384

    def __init__(self, parent=None, *, root=None, python=None, script=None,
                 startup_timeout_ms=150_000, stop_timeout_ms=15_000):
        super().__init__(parent)
        self.root = Path(root) if root is not None else app_root()
        self.python = Path(python) if python is not None else self.root / '.experiments/xvc-env/Scripts/python.exe'
        self.script = Path(script) if script is not None else self.root / 'src/voice_studio/xvc_worker_entry.py'
        self.startup_timeout_ms = startup_timeout_ms
        self.stop_timeout_ms = stop_timeout_ms
        self.process = QProcess(self)
        self.process.started.connect(self._started)
        self.process.readyReadStandardOutput.connect(self._stdout)
        self.process.readyReadStandardError.connect(self._stderr)
        self.process.errorOccurred.connect(self._error)
        self.process.finished.connect(self._finished)
        self.startup_timer = QTimer(self)
        self.startup_timer.setSingleShot(True)
        self.startup_timer.timeout.connect(self._startup_timeout)
        self.stop_timer = QTimer(self)
        self.stop_timer.setSingleShot(True)
        self.stop_timer.timeout.connect(self._force_kill)
        self.state = 'idle'
        self.active = False
        self._descriptor = None
        self._reset()

    def _reset(self):
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self._buffer = ''
        self._discard_line = False
        self.stderr_tail = b''
        self._stop_requested = False
        self._stop_sent = False
        self._forced = False
        self._closing = False
        self._failure = ''
        self._stopped = None

    def start(self, input_key, sink_spec, device_index=0, report_path=None, monitor_key=None, speaker_focus=False,
              reference_id=None, hum_filter='off'):
        """Start exactly one child, using explicit endpoints and no device changes."""
        if self.active or self.process.state() != QProcess.NotRunning:
            return False
        self._reset()
        try:
            if (not isinstance(input_key, str) or not input_key.strip() or len(input_key) > 4096
                    or any(ord(c) < 32 for c in input_key)):
                raise ValueError('请选择有效的实体麦克风')
            if type(device_index) is not int or device_index < 0:
                raise ValueError('请选择有效的 NVIDIA 显卡')
            if type(speaker_focus) is not bool:
                raise ValueError('声纹参数无效。')
            if monitor_key is not None and not self._valid_monitor_key(monitor_key):
                raise ValueError('请选择有效的耳返播放设备')
            from .personal_voices import is_personal
            if reference_id is not None and not is_personal(reference_id):
                raise ValueError('参考录音标识无效。')
            if hum_filter not in ('off','auto','50','60'):
                raise ValueError('除电流声选项无效。')
            self.personal_reference = bool(reference_id)
            spec = normalize_output(sink_spec)
            if spec is None:
                raise ValueError('请选择声域原生声卡线路')
            self._descriptor = tempfile.TemporaryDirectory(prefix='voxmod-xvc-')
            sink_path = Path(self._descriptor.name) / 'sink.json'
            sink_path.write_text(json.dumps(spec, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            args = ['-I', '-B', '-u', str(self.script), '--input-key', input_key,
                    '--sink-json', str(sink_path), '--device-index', str(device_index), '--control-stdin']
            if reference_id:
                args += ['--reference-id', reference_id]
            if hum_filter != 'off':
                args += ['--hum-filter',hum_filter]
            if report_path is not None:
                args += ['--report', str(Path(report_path))]
            if monitor_key is not None:
                args += ['--monitor-key', monitor_key]
            if speaker_focus:
                args.append('--speaker-focus')
            environment = QProcessEnvironment.systemEnvironment()
            environment.insert('PYTHONIOENCODING', 'utf-8')
            environment.insert('VOICE_STUDIO_USER_DATA', str(user_root().resolve()))
            for key in ('HF_HUB_OFFLINE', 'TRANSFORMERS_OFFLINE', 'HF_HUB_DISABLE_TELEMETRY'):
                environment.insert(key, '1')
            self.process.setProcessEnvironment(environment)
            self.process.setProgram(str(self.python))
            self.process.setArguments(args)
            self.process.setWorkingDirectory(str(self.root))
        except (OSError, TypeError, ValueError) as exc:
            self._remove_descriptor()
            self.failed.emit(str(exc))
            return False
        self.active = True
        self.busy.emit(True)
        self._state('loading')
        # Progress events do not renew the absolute startup deadline.
        self.startup_timer.start(max(1, self.startup_timeout_ms))
        self.process.start()
        return True

    def _state(self, state, **extra):
        self.state = state
        self.message.emit(dict(event='state', state=state, engine_id='xvc', **extra))

    def _started(self):
        if self._stop_requested:
            self._send_stop()

    @staticmethod
    def _valid_monitor_key(value):
        return (isinstance(value, str) and len(value) <= 4096
                and not any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value))

    def set_monitor(self, output_key):
        """Request explicit headphones, or disable with ''; the CLI ACK is final."""
        return self._valid_monitor_key(output_key) and self._control(command='monitor', output_key=output_key)

    def set_speaker_mode(self, mode):
        return mode in FILTER_MODES and self._control(command='speaker_mode', mode=mode)

    def _control(self, **fields):
        if (not self.active or self.state != 'running' or self._stop_requested
                or self._stopped is not None or self.process.state() != QProcess.Running):
            return False
        packet = (json.dumps(fields, ensure_ascii=False) + '\n').encode('utf-8')
        return self.process.write(packet) == len(packet)

    def stop(self):
        if not self.active:
            return False
        if not self._stop_requested:
            self._stop_requested = True
            self.startup_timer.stop()
            self._state('stopping')
            self.stop_timer.start(max(1, self.stop_timeout_ms))
        if self.process.state() == QProcess.Running:
            self._send_stop()
        return True

    def _send_stop(self):
        if not self._stop_sent:
            self._stop_sent = True
            self.process.write(b'stop\n')
            # The CLI accepts either this line or EOF as graceful cancellation.
            self.process.closeWriteChannel()

    def _startup_timeout(self):
        if self.active and self.state == 'loading':
            self._failure = '参考音色启动超时，正在停止并释放资源'
            self.stop()

    def _force_kill(self):
        if self.active and self.process.state() != QProcess.NotRunning:
            self._forced = True
            if not self._failure:
                self._failure = '参考音色进程未及时退出，已强制停止；请重新启动'
            self.process.kill()

    def _stdout(self):
        self._feed(self._decoder.decode(bytes(self.process.readAllStandardOutput())))

    def _feed(self, content, final=False):
        self._buffer += content
        while '\n' in self._buffer:
            line, self._buffer = self._buffer.split('\n', 1)
            if not self._discard_line and len(line) <= self.MAX_LINE:
                self._line(line)
            self._discard_line = False
        if len(self._buffer) > self.MAX_LINE:
            self._buffer = ''
            self._discard_line = True
        if final and self._buffer and not self._discard_line:
            self._line(self._buffer)
            self._buffer = ''

    @staticmethod
    def _number(value, default=0.0):
        if type(value) in (int, float) and math.isfinite(value):
            return value
        return default

    def _line(self, line):
        try:
            data = json.loads(line, parse_constant=lambda _: None)
        except (ValueError, RecursionError):
            return  # Third-party model stdout is not a CLI event.
        if not isinstance(data, dict):
            return
        event = data.get('event')
        if event == 'state':
            phase = data.get('state')
            if self._stop_requested or self._stopped is not None:
                return
            if phase not in ('loading', 'running') or (self.state == 'running' and phase == 'loading'):
                return
            if phase == 'running':
                self.startup_timer.stop()
                engine = data.get('engine') if isinstance(data.get('engine'), dict) else {}
                data['device'] = str(data.get('device') or engine.get('device') or 'cuda')
                data['block_ms'] = 120
            self.state = phase
            data['engine_id'] = 'xvc'
        elif event == 'health':
            if self._stop_requested or self._stopped is not None:
                return
            engine = data.get('engine') if isinstance(data.get('engine'), dict) else {}
            timing = data.get('completed_window_ms') if isinstance(data.get('completed_window_ms'), dict) else {}
            sink = data.get('audio_sink') if isinstance(data.get('audio_sink'), dict) else {}
            data['infer_ms'] = self._number(data.get('infer_ms'), self._number(engine.get('last_completed_window_ms')))
            data['underruns'] = self._number(data.get('underruns'), self._number(sink.get('health_underruns')))
            levels = data.get('levels_available') is True
            data['input_level'] = self._number(data.get('input_level')) if levels else 0
            data['output_level'] = self._number(data.get('output_level')) if levels else 0
            data['levels_available'] = levels
            data['block_ms'] = 120
            data['processing_timings'] = dict(p95_ms=self._number(timing.get('p95')))
        elif event == 'progress':
            if self._stop_requested or self._stopped is not None:
                return
            text = str(data.get('message', ''))
            translations = {'Checking': '正在检查设备与音频线路…',
                            'Validating': '正在加载自然女声模型…',
                            'Loading': '正在加载自然女声模型…',
                            'Warming': '正在预热自然女声模型…',
                            'Completing': '正在预热自然女声模型…'}
            for prefix, translated in translations.items():
                if text.startswith(prefix):
                    data['detail'] = text
                    data['message'] = (translated.replace('自然女声','参考音色')
                                       if getattr(self, 'personal_reference', False) else translated)
                    break
        elif event == 'error':
            self._failure = str(data.get('message') or '参考音色推理失败')
        elif event == 'monitor':
            if self._stop_requested or self._stopped is not None:
                return
        elif event == 'stopped':
            self._stopped = dict(data)
            self.startup_timer.stop()
            if not self.stop_timer.isActive():
                self.stop_timer.start(max(1, self.stop_timeout_ms))
            # Cleanup may be reported before final report I/O/process exit.
            if self.state != 'stopping':
                self._state('stopping')
        else:
            return
        self.message.emit(data)

    def _stderr(self):
        self.stderr_tail = (self.stderr_tail + bytes(self.process.readAllStandardError()))[-self.STDERR_TAIL:]

    def _error(self, error):
        if error == QProcess.FailedToStart and self.active:
            self._failure = '无法启动参考音色运行环境：' + self.process.errorString()
            self._complete(-1)

    def _finished(self, code, status):
        if not self.active:
            return
        self._stdout()
        self._feed(self._decoder.decode(b'', final=True), final=True)
        self._stderr()
        self._complete(code)

    def _complete(self, code):
        self.startup_timer.stop()
        self.stop_timer.stop()
        cleanup = bool(self._stopped and self._stopped.get('cleanup_complete') is True and not self._forced)
        if not self._failure and (code != 0 or not cleanup or self._stopped.get('status') == 'error'):
            detail = self.stderr_tail.decode('utf-8', errors='replace').strip()[-1000:]
            self._failure = '参考音色进程已退出，未完成正常停止确认' + ('：' + detail if detail else '')
        self.active = False
        self._remove_descriptor()
        self._state('idle', cleanup_complete=cleanup, exit_code=code)
        self.busy.emit(False)
        if self._failure and not self._closing:
            self.failed.emit(self._failure)

    def _remove_descriptor(self):
        if self._descriptor is not None:
            self._descriptor.cleanup()
            self._descriptor = None

    def close(self, timeout_ms=None):
        """Wait for graceful cleanup, then kill as a bounded shutdown fallback."""
        self._closing = True
        if not self.active:
            return self.process.state() == QProcess.NotRunning
        self.stop()
        budget = self.stop_timeout_ms if timeout_ms is None else max(0, timeout_ms)
        if not self.process.waitForFinished(budget):
            self._force_kill()
            self.process.waitForFinished(1500)
        return self.process.state() == QProcess.NotRunning
