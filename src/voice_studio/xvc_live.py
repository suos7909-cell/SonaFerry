"""Local X-VC worker for the selected reference and explicit audio route.

JSONL events go to stdout; model diagnostics go to stderr. No microphone audio
is recorded or uploaded. Real devices must only be exercised after the separate
official-model feasibility gate has passed and ownership is coordinated.
"""
from __future__ import annotations

import argparse
from collections import deque
import contextlib
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys
import threading
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from voice_studio.audio_pool import BlockPool
from voice_studio.xvc_output import WasapiOutput, output_plan, validate_monitor_device
from voice_studio.speaker_profile import FILTER_MODES
from voice_studio.xvc_stream import XvcStream
from voice_studio.xvc_silence import XvcSilenceGuard


def configure_stdio(streams=None):
    for stream in streams if streams is not None else (sys.stdout, sys.stderr, sys.stdin):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is not None:
            try:
                reconfigure(encoding='utf-8', errors='replace')
            except (OSError, ValueError):
                pass  # Test streams or already-closed/read stdin may be immutable.


configure_stdio()
REFERENCE = (ROOT / 'data/previews/rvc_1e06a35d8669464f72e4-preview4.wav').resolve()
CAPTURE_FRAMES, OUTPUT_FRAMES = 960, 5760
_STDOUT, _PRINT_LOCK = sys.stdout, threading.Lock()


def emit_json(event, **data):
    with _PRINT_LOCK:
        _STDOUT.write(json.dumps(dict(event=event, **data), ensure_ascii=False, allow_nan=False) + '\n')
        _STDOUT.flush()


@dataclass(frozen=True)
class LiveConfig:
    input_key: str
    sink_spec: dict
    device_index: int = 0
    seconds: float | None = None
    monitor_key: str | None = None
    speaker_focus: bool = False
    reference_id: str | None = None
    hum_filter: str = "off"

    def validate(self):
        if not isinstance(self.input_key, str) or not self.input_key.strip():
            raise ValueError('An explicit physical input endpoint key is required')
        if not isinstance(self.sink_spec, dict):
            raise ValueError('An explicit native Feed JSON object is required')
        if type(self.device_index) is not int or self.device_index < 0:
            raise ValueError('CUDA device index must be nonnegative')
        if self.seconds is not None and (type(self.seconds) not in (int, float)
                or not math.isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError('seconds must be positive and finite')
        if self.monitor_key is not None:
            validate_monitor_key(self.monitor_key)
        from voice_studio.personal_voices import is_personal
        if self.reference_id is not None and not is_personal(self.reference_id):
            raise ValueError('参考音色无效，请从本机音色库重新选择。')
        if self.hum_filter not in ('auto','50','60','off'):
            raise ValueError('除电流声选项无效。')
        if self.sink_spec.get('kind') == 'monitor-only' and self.monitor_key:
            raise ValueError('本机耳返只允许一个播放端。')
        if type(self.speaker_focus) is not bool:
            raise ValueError('声纹参数无效。')
        return self


class OutputFifo:
    """Bounded float32 reblocking for variable-length SoXR output."""
    capacity = OUTPUT_FRAMES * 3

    def __init__(self):
        self.data = np.zeros(self.capacity, dtype=np.float32)
        self.pending_samples = 0

    def push(self, audio):
        if (not isinstance(audio, np.ndarray) or audio.dtype != np.dtype('float32')
                or audio.ndim != 1 or not np.isfinite(audio).all()):
            raise ValueError('Output resampler must return finite mono float32 PCM')
        end = self.pending_samples + len(audio)
        if end > self.capacity:
            raise RuntimeError('Bounded output FIFO overflow; refusing stale audio accumulation')
        self.data[self.pending_samples:end] = audio
        self.pending_samples = end

    def pop(self):
        if self.pending_samples < OUTPUT_FRAMES:
            return None
        audio = self.data[:OUTPUT_FRAMES].copy()
        remaining = self.pending_samples - OUTPUT_FRAMES
        self.data[:remaining] = self.data[OUTPUT_FRAMES:self.pending_samples]
        self.data[remaining:] = 0
        self.pending_samples = remaining
        return audio

    def clear(self):
        self.data.fill(0)
        self.pending_samples = 0


def validate_input_device(device, sink_spec):
    from voice_studio.audio_inventory import is_physical_microphone
    if not is_physical_microphone(device) or device['endpoint_id'] == sink_spec['capture_endpoint_id']:
        raise ValueError('Select one resolved active physical WASAPI microphone, not loopback/Feed')
    return device


def validate_monitor_key(key):
    if (not isinstance(key, str) or len(key) > 4096
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in key)):
        raise ValueError('Monitor key must be an explicit bounded endpoint key, or empty to disable')
    return key


class RealBackend:
    """Lazy real I/O; constructing this object opens nothing and imports no model."""
    def probe(self):
        from voice_studio.audio_inventory import query_audio_devices
        return query_audio_devices(refresh=False)

    def read_defaults(self):
        from voice_studio.routing import WindowsAudio
        return WindowsAudio().defaults()

    def preflight(self, config):
        import sounddevice as sd
        from voice_studio.runtime import choose_device
        from voice_studio.driver_feed_protocol import normalize_feed_sink, validate_feed_capture
        from voice_studio.audio_hardware import windows_audio_endpoints
        from voice_studio.route_adapters import feed_preflight
        devices = self.probe()
        if config.sink_spec.get('kind') in ('paired-wasapi','monitor-only'):
            spec = output_plan(config.sink_spec, devices)
            sd.check_output_settings(device=spec['device_index'], channels=2, samplerate=48000,
                                     dtype='float32', extra_settings=sd.WasapiSettings(auto_convert=True))
        else:
            spec = normalize_feed_sink(config.sink_spec)
            if spec is None or spec['kind'] != 'voxmod-audio-feed-v1':
                raise ValueError('请选择已配对的虚拟麦克风或本机耳返。')
            endpoints = windows_audio_endpoints()
            validate_feed_capture(spec, endpoints)
            status = feed_preflight(spec, endpoints)
            if status.get('ready') is not True:
                raise ValueError('虚拟麦克风未准备好，请刷新设备。' + str(status.get('status')))
        device = choose_device(devices, config.input_key, 'input')
        validate_input_device(device, spec)
        extra = sd.WasapiSettings(auto_convert=True)
        settings = dict(device=device['index'], samplerate=48000, dtype='float32', extra_settings=extra)
        channels = 1
        try:
            sd.check_input_settings(channels=1, **settings)
        except sd.PortAudioError as exc:
            if device.get('max_input_channels', 0) < 2 or not any(code in exc.args for code in (-9998, -9994)):
                raise
            sd.check_input_settings(channels=2, **settings)
            channels = 2
        return dict(input_device=device, channels=channels, extra=extra, sink_spec=spec)

    def load_engine(self, reference, device_index):
        from voice_studio.xvc_engine import XvcAssets, XvcEngine
        return XvcEngine(XvcAssets.default(ROOT), reference=reference, device_index=device_index)

    def make_resampler(self, in_rate, out_rate):
        import soxr
        return soxr.ResampleStream(in_rate, out_rate, 1, dtype='float32', quality='HQ')

    def make_sink(self, spec, cancellation):
        if spec.get('kind') in ('paired-wasapi','monitor-only'):
            return WasapiOutput(self,spec,cancellation)
        from voice_studio.audio_sinks import create_audio_sink
        return create_audio_sink(spec, block_frames=OUTPUT_FRAMES, cancellation=cancellation,
                                 playback_reserve_frames=1920)

    def open_capture(self, plan, callback, cancellation):
        import sounddevice as sd
        from voice_studio.audio_streams import open_audio_streams
        specs = [dict(name='input', kind='InputStream', kwargs=dict(
            device=plan['input_device']['index'], channels=plan['channels'], samplerate=48000,
            blocksize=CAPTURE_FRAMES, dtype='float32', callback=callback, extra_settings=plan['extra']))]
        return open_audio_streams(sd, specs, cancellation)

    def close_capture(self, streams):
        from voice_studio.audio_streams import close_audio_streams
        close_audio_streams(streams)

    def preflight_monitor(self, key):
        import sounddevice as sd
        from voice_studio.runtime import choose_device
        validate_monitor_key(key)
        device = validate_monitor_device(choose_device(self.probe(), key, 'output'))
        extra = sd.WasapiSettings(auto_convert=True)
        sd.check_output_settings(device=device['index'], channels=2, samplerate=48000,
                                 dtype='float32', extra_settings=extra)
        return dict(output_device=device, extra=extra)

    def open_monitor(self, plan, callback, cancellation):
        import sounddevice as sd
        from voice_studio.audio_streams import open_audio_streams
        specs = [dict(name='monitor', kind='OutputStream', kwargs=dict(
            device=plan['output_device']['index'], channels=2, samplerate=48000,
            blocksize=CAPTURE_FRAMES, dtype='float32', callback=callback,
            extra_settings=plan['extra']))]
        return open_audio_streams(sd, specs, cancellation)

    def close_monitor(self, streams):
        self.close_capture(streams)

    @contextlib.contextmanager
    def monitor_context(self):
        """Own COM on the thread that opens, runs and closes WASAPI output."""
        state = dict(kind='noop', owner_thread=threading.get_ident(), initialized=False, released=False)
        if sys.platform != 'win32':
            yield state
            return
        import ctypes
        ole = ctypes.WinDLL('ole32')
        ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole.CoInitializeEx.restype = ctypes.c_int32
        ole.CoUninitialize.argtypes = []
        ole.CoUninitialize.restype = None
        result = int(ole.CoInitializeEx(None, 0))  # COINIT_MULTITHREADED
        if result not in (0, 1):  # S_OK / S_FALSE both own one matching release.
            raise RuntimeError(f'Windows 耳返线程 MTA 初始化失败 (HRESULT 0x{result & 0xffffffff:08X})')
        state.update(kind='windows-com-mta', initialized=True, hresult=result)
        try:
            yield state
        finally:
            if state.get('streams_closed', True):
                ole.CoUninitialize()
                state['released'] = True
            else:
                # Never release the apartment beneath an unconfirmed live stream.
                state['release_deferred_due_to_open_streams'] = True

    def pump(self):
        pass  # The real PortAudio callback is the only capture producer.


class FeedContinuityGuard:
    """Tolerate brief zero-fill underruns without hiding native health counters."""
    window_seconds = 5.
    budget_frames = 5760  # One fixed 120-ms hop at 48 kHz.
    raw_counters = ('driver_dropped_stale_frames', 'driver_rejected_overflow_frames')
    counters = ('health_dropped', 'health_underruns', 'health_underrun_frames') + raw_counters

    def __init__(self):
        self._last = dict.fromkeys(self.counters, 0)
        self._events = deque(maxlen=self.budget_frames)
        self._last_time = None
        self.rolling_frames = self.warning_events = 0
        self.stop_reason = None
        self._overflow_seen = self.driver_overflow_stats_pending = False
        self._last_delivery_status = None

    def _reject(self, message):
        self.stop_reason = message
        raise RuntimeError(message)

    def observe(self, health, now):
        if (type(now) not in (int, float) or not math.isfinite(now)
                or self._last_time is not None and now < self._last_time):
            self._reject('Native Feed continuity clock is invalid or regressed')
        if not isinstance(health, dict):
            self._reject('Native Feed health snapshot is invalid')
        delivery = health.get('delivery_status')
        if delivery not in {'unverified_capture_running', 'unverified_waiting_capture_consumer'}:
            self._reject('Native Feed delivery status is invalid')
        pending_overflow = (health.get('driver_rejected_overflow_frames') is None
            and type(health.get('stats_queries')) is int and health['stats_queries'] == 0
            and not self._overflow_seen)
        for name in self.counters:
            if name == 'driver_rejected_overflow_frames' and pending_overflow:
                continue  # Native's declared pre-first-stats state, not a zero readback.
            value = health.get(name)
            if type(value) is not int or value < self._last[name]:
                self._reject('Native Feed counter is invalid or regressed: ' + name)
        delta = health['health_underrun_frames']-self._last['health_underrun_frames']
        previous, previous_status = self._last, self._last_delivery_status
        previous_overflow_pending = self.driver_overflow_stats_pending
        self._last = {name: health[name] if health[name] is not None else self._last[name]
                      for name in self.counters}
        self.driver_overflow_stats_pending = pending_overflow
        self._overflow_seen = self._overflow_seen or not pending_overflow
        self._last_time = now
        self._last_delivery_status = delivery
        if health['health_dropped']:
            self._reject('Native Feed delivery discontinuity: health_dropped')
        if previous_status == delivery == 'unverified_capture_running':
            for name in self.raw_counters:
                if name == 'driver_rejected_overflow_frames' and previous_overflow_pending:
                    continue  # First actual readback establishes this raw baseline.
                if self._last[name] > previous[name]:
                    self._reject('Native Feed active-capture counter increased: ' + name)
        while self._events and self._events[0][0] <= now-self.window_seconds:
            self.rolling_frames -= self._events.popleft()[1]
        if delta:
            self._events.append((now, delta))
            self.rolling_frames += delta
        if self.rolling_frames >= self.budget_frames:
            self._reject('Native Feed underrun budget exhausted: at least 120ms in rolling 5 seconds')
        if delta:
            self.warning_events += 1
            return dict(underrun_delta_frames=delta, underrun_delta_ms=delta/48,
                        rolling_underrun_frames=self.rolling_frames,
                        rolling_underrun_ms=self.rolling_frames/48)
        return None

    def snapshot(self):
        counters = dict(self._last)
        if self.driver_overflow_stats_pending:
            counters['driver_rejected_overflow_frames'] = None
        return dict(window_seconds=self.window_seconds, budget_frames=self.budget_frames,
            budget_ms=120, rolling_underrun_frames=self.rolling_frames,
            rolling_underrun_ms=self.rolling_frames/48, warning_events=self.warning_events,
            last_counters=counters, last_observed_at=self._last_time,
            driver_overflow_stats_pending=self.driver_overflow_stats_pending,
            last_delivery_status=self._last_delivery_status,
            stop_reason=self.stop_reason, native_counters_modified=False,
            existing_rearm_reserve_removed=False)


class ProcessedMonitor:
    """Optional CPU playback owner. Never blocks inference on device operations.

    Only this lifecycle thread opens/closes output. The stdin thread queues a
    latest intent; inference queues at most one already-submitted Feed block.
    Playback overflow disables this branch, aborts its stream, then clears PCM.
    """
    def __init__(self, backend, cancellation, emit):
        self.backend, self.cancel, self.emit = backend, cancellation, emit
        self._lock = threading.Lock()
        self._wake, self._stop = threading.Event(), threading.Event()
        self._commands, self._pcm = deque(), deque()
        self._thread = None
        self.streams, self.pool = [], None
        self.state, self.output_key, self.device = 'disabled', '', None
        self._render_enabled = self._blocked = False
        self._unowned_cleanup_failure = False
        self._context_cleanup_error = False
        self.thread_context = dict(kind='not_started', initialized=False, released=False)
        self._generation = self._status_at_open = 0
        self._intent_generation = 0
        self._fault = None
        self.callback_status = self.published_frames = self.submitted_frames = 0
        self.dropped_blocks = self.discarded_frames = self.underruns = 0
        self.startup_underruns = 0
        self.pool_dropped = self.switches = 0
        self.cleanup_errors = deque(maxlen=16)
        self.warnings = deque(maxlen=16)
        self.stream_info = None

    def _announce(self, state, message=None):
        self.state = state
        if state in {'failed', 'disconnected'} and message:
            self.warnings.append(message)
        data = dict(state=state, output_key=self.output_key, device=self.device)
        if message:
            data['message'] = message
        self.emit('monitor', **data)

    def reject_initial(self, key, error):
        self.output_key = key
        self._announce('failed', '耳返预检失败，变声输出继续：' + str(error))

    def request(self, key, plan=None):
        validate_monitor_key(key)
        with self._lock:
            self._commands.clear()  # Latest user intent supersedes stale toggles.
            self._intent_generation += 1
            self._commands.append((key, plan, self._intent_generation))
        self._wake.set()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='XVC.Monitor', daemon=True)
            self._thread.start()

    def submit(self, block):
        if (not isinstance(block, np.ndarray) or block.dtype != np.dtype('float32')
                or block.shape != (OUTPUT_FRAMES,) or not np.isfinite(block).all()):
            raise ValueError('Monitor accepts only the finite float32[5760] processed Feed block')
        with self._lock:
            if not self._render_enabled or self._stop.is_set():
                return False
            if self._pcm:
                self.dropped_blocks += len(self._pcm)+1
                self.discarded_frames += (len(self._pcm)+1)*OUTPUT_FRAMES
                self._pcm.clear()
                self._render_enabled = False  # Next callback emits zero, not stale queued speech.
                self._fault = '耳返提交积压，已丢弃旧监听数据；变声输出继续'
            else:
                self._pcm.append(block.copy())
                self.submitted_frames += len(block)
        self._wake.set()
        return True

    def _close_active(self):
        self._render_enabled = False
        with self._lock:
            self.discarded_frames += len(self._pcm)*OUTPUT_FRAMES
            self._pcm.clear()
        if self._unowned_cleanup_failure:
            return False  # open_audio_streams could not release its partial attempt.
        if self.streams:
            try:
                self.backend.close_monitor(self.streams)
            except Exception as exc:
                self._blocked = True
                self.cleanup_errors.append(str(exc))
                return False  # Keep ownership; callbacks are muted and replacement is prohibited.
        pool = self.pool
        if pool is not None:
            self.underruns += pool.underruns
            self.startup_underruns += pool.startup_underruns
            self.pool_dropped += pool.dropped
            self.discarded_frames += len(pool.ready)*OUTPUT_FRAMES
            if pool._output_index is not None:
                self.discarded_frames += OUTPUT_FRAMES-pool._output_offset
            pool.clear()  # Only after the callback's stream is confirmed closed.
        self.pool, self.streams = None, []
        self._blocked = False
        return True

    def _fail(self, message, state='failed'):
        closed = self._close_active()
        self._announce(state if closed else 'failed', message)

    def _apply(self, key, plan, intent_generation):
        if key == self.output_key and self._render_enabled:
            self._announce('running')
            return
        if not self._close_active():
            self._announce('failed', '无法确认旧耳返设备已关闭，暂不打开替代设备；变声输出继续')
            return
        self.output_key = key
        if not key:
            self._announce('disabled')
            return
        try:
            if self._blocked:
                raise RuntimeError('Previous monitor device cleanup is uncertain')
            plan = plan or self.backend.preflight_monitor(key)
            self.device = plan['output_device'].get('name')
            pool = BlockPool(OUTPUT_FRAMES, 2, count=2, playback_reserve_frames=1920,
                             fade_frames=240)
            self.pool = pool
            self._generation += 1
            generation = self._generation
            def callback(output, count, times, status):
                if status:
                    self.callback_status += 1
                if self._render_enabled and generation == self._generation:
                    pool.render_chunk(output)
                else:
                    output.fill(0)
            self.streams, self.stream_info = self.backend.open_monitor(plan, callback, self.cancel)
            with self._lock:
                superseded = intent_generation != self._intent_generation
            if superseded or self._stop.is_set() or self.cancel.is_set():
                # A slow driver open must not reactivate a now-disabled route
                # or send a stale running ACK after the user's next request.
                if not self._close_active():
                    self._announce('failed', '过期耳返设备无法确认关闭；变声输出继续')
                return
            self._status_at_open = self.callback_status
            self._render_enabled = True
            self.switches += 1
            self._announce('running')
        except Exception as exc:
            from voice_studio.audio_streams import AudioStreamCleanupError
            if isinstance(exc, AudioStreamCleanupError):
                self._blocked = True
                self._unowned_cleanup_failure = True
                self.cleanup_errors.append(str(exc))
            self._fail('耳返设备打开失败，变声输出继续：' + str(exc))

    def _run(self):
        try:
            with self.backend.monitor_context() as state:
                self.thread_context = state
                try:
                    self._run_loop()
                finally:
                    state['streams_closed'] = not self.streams and not self._blocked
        except Exception as exc:
            self.thread_context['error'] = str(exc)
            if self.thread_context.get('initialized') and not self.thread_context.get('released'):
                self._context_cleanup_error = True
                self.cleanup_errors.append('Monitor thread context cleanup: ' + str(exc))
            self._fail('耳返线程初始化或释放异常，变声输出继续：' + str(exc))

    def _run_loop(self):
        try:
            while not self._stop.is_set() and not self.cancel.is_set():
                self._wake.wait(.01)
                self._wake.clear()
                with self._lock:
                    command = self._commands.popleft() if self._commands else None
                    fault, self._fault = self._fault, None
                if fault:
                    self._fail(fault)
                if command is not None:
                    self._apply(*command)
                if self._render_enabled:
                    if any(not stream.active for stream in self.streams):
                        self._fail('耳返设备已断开，变声输出继续', 'disconnected')
                    elif self.callback_status != self._status_at_open:
                        self._fail('耳返回调报告设备状态异常，变声输出继续', 'disconnected')
                with self._lock:
                    block = self._pcm.popleft() if self._pcm else None
                if block is not None and self._render_enabled:
                    stereo = np.repeat(block[:, None], 2, axis=1)
                    if not self.pool.produce(stereo):
                        self.dropped_blocks += 1
                        self.discarded_frames += OUTPUT_FRAMES
                        self._fail('耳返播放池已满，已停止并清空旧监听数据；变声输出继续')
                    else:
                        self.published_frames += len(block)
        except Exception as exc:
            self._fail('耳返支路异常，变声输出继续：' + str(exc))
        finally:
            self._close_active()

    def snapshot(self):
        pool = self.pool
        with self._lock:
            pending = len(self._pcm)*OUTPUT_FRAMES
            commands = len(self._commands)
        if pool is not None:
            pending += len(pool.ready)*OUTPUT_FRAMES
            if pool._output_index is not None:
                pending += OUTPUT_FRAMES-pool._output_offset
        startup = self.startup_underruns + (pool.startup_underruns if pool else 0)
        total = self.underruns + (pool.underruns if pool else 0)
        return dict(state=self.state, enabled=self._render_enabled, output_key=self.output_key,
            device=self.device, submitted_frames=self.submitted_frames, published_frames=self.published_frames,
            pending_frames=pending, control_queue_commands=commands,
            maximum_control_queue_commands=1, maximum_publish_queue_frames=OUTPUT_FRAMES,
            playback_pool_capacity_frames=OUTPUT_FRAMES*2, playback_reserve_ms=40,
            callback_ms=20, callback_status=self.callback_status,
            underruns=total, startup_underruns=startup, playback_underruns=total-startup,
            dropped_blocks=self.dropped_blocks, pool_dropped=self.pool_dropped+(pool.dropped if pool else 0),
            discarded_frames=self.discarded_frames, switches=self.switches,
            stream_info=self.stream_info, warnings=list(self.warnings),
            thread_context=dict(self.thread_context),
            cleanup_complete=not self.streams and not self._blocked and not self._context_cleanup_error,
            cleanup_errors=list(self.cleanup_errors), end_to_end_latency_measured=False)

    def stop(self):
        self._render_enabled = False
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            if self._thread.is_alive():
                self._blocked = True
                self.cleanup_errors.append('Monitor lifecycle worker did not close within 3 seconds')
        return self.snapshot()


class _Cancelled(Exception):
    pass


class LiveSession:
    """One serial inference owner; callbacks only copy PCM and increment status."""
    def __init__(self, config, *, backend=None, cancellation=None, emit=emit_json, clock=time.perf_counter):
        self.config = config.validate()
        self.backend = backend or RealBackend()
        self.cancel = cancellation or threading.Event()
        self.emit, self.clock = emit, clock
        self.monitor = ProcessedMonitor(self.backend, self.cancel, self.emit)
        self.feed_continuity = FeedContinuityGuard()
        self.stop_reason = None
        self.pool = None
        self.callback_status = 0
        self.core = XvcStream(max_pending_hops=3)
        self.silence_guard = XvcSilenceGuard()
        self.cleanup = None
        if config.hum_filter != 'off':
            from voice_studio.line_noise import VoiceCleanup
            self.cleanup = VoiceCleanup(config.hum_filter)
        self.focus_hops = None
        self.requested_speaker_mode = None
        self.fifo = OutputFifo()
        self.timings = deque(maxlen=512)
        self.completed_windows = self.over_budget_windows = self.submitted_frames = 0
        self.input_frames = self.resampled_input_frames = 0
        self.maximum_core_pending_samples = 0
        self.maximum_capture_queue_age_ms = 0.
        self.capture_streams = []
        self.input_level = self.output_level = 0.
        self.signal_peak_max = {key: 0. for key in ['capture_mono', 'raw_model_full_window',
            'overlapped_model_hop', 'gated_hop', 'resampled_output', 'submitted_feed']}
        self.output_near_full_scale_samples = 0
        self.report = dict(schema='voxmod.experimental-xvc-live.v1', status='new', errors=[],
            reference=self.config.reference_id or 'bundled', experimental=True, game_load_tested=False,
            subjective_naturalness_certified=False, end_to_end_latency_measured=False,
            delivery_verified=False, microphone_audio_saved=False, network_used=False,
            hum_filter=config.hum_filter, preprocessing='48k mono -> optional line noise filter -> stateful SoXR HQ 16k',
            output_silence_protection='Post-model hop envelope only: peak below 1e-4 in current + real lookahead, excludes history; 120ms hold after activity, 20ms fades; startup closed; every model forward retained',
            offline_preprocessing_parity_claimed=False,
            warmup=dict(completed=False, completed_window_ms=[],
                input='38400 zero-valued samples; CUDA warmup only, not speech or quality evidence'),
            capture_callback_frames=CAPTURE_FRAMES, capture_pool_blocks=16,
            engine_hop_ms=120, output_packet_frames=OUTPUT_FRAMES,
            resampling={key: dict(backend='soxr.ResampleStream', quality='HQ', output_rate=rate,
                current_delay_output_samples=0., maximum_delay_output_samples=0.,
                current_delay_ms=0., maximum_delay_ms=0., maximum_output_chunk_samples=0,
                total_output_samples=0)
                for key, rate in [('input', 16000), ('output', 48000)]})

    def request_stop(self, reason='cancelled'):
        if self.stop_reason is None:
            self.stop_reason = reason
        self.cancel.set()

    def request_monitor(self, key):
        self.monitor.request(key)

    def request_speaker_mode(self, mode):
        # The control thread only publishes a preference. All signal state
        # remains owned by the processing thread, including pending hop masks.
        if self.config.speaker_focus and mode in FILTER_MODES:
            self.requested_speaker_mode = mode

    def _check_capture(self):
        if self.cancel.is_set():
            raise _Cancelled()
        if self.pool is not None and (self.pool.dropped or self.callback_status):
            raise RuntimeError('Capture discontinuity/backlog detected; stopping and discarding queued speech')
        if any(not stream.active for stream in self.capture_streams):
            raise RuntimeError('Capture device disconnected')

    def _check_feed(self, sink):
        if isinstance(sink, WasapiOutput):
            sink.check_error()
            return
        warning = self.feed_continuity.observe(sink.snapshot(), self.clock())
        if warning is not None:
            self.emit('warning', stage='feed_continuity',
                message='音频输出短暂抖动，已继续变声', **warning)

    def _observe_resampler(self, name, resampler, output_samples):
        samples = float(resampler.delay())
        if not math.isfinite(samples) or samples < 0:
            raise ValueError('Invalid SoXR pending-output delay')
        row = self.report['resampling'][name]
        row['current_delay_output_samples'] = samples
        row['maximum_delay_output_samples'] = max(samples, row['maximum_delay_output_samples'])
        row['current_delay_ms'] = samples/row['output_rate']*1000
        row['maximum_delay_ms'] = row['maximum_delay_output_samples']/row['output_rate']*1000
        row['maximum_output_chunk_samples'] = max(row['maximum_output_chunk_samples'], output_samples)
        row['total_output_samples'] += output_samples

    def _health(self, engine, sink):
        ordered = sorted(self.timings)
        def percentile(q):
            if not ordered:
                return None
            x = (len(ordered)-1)*q
            lo, hi = math.floor(x), math.ceil(x)
            return ordered[lo] + (ordered[hi]-ordered[lo])*(x-lo)
        return dict(completed_windows=self.completed_windows, over_120ms_windows=self.over_budget_windows,
            completed_window_ms=dict(retained_samples=len(ordered), p50=percentile(.5),
                p95=percentile(.95), p99=percentile(.99), maximum=max(ordered) if ordered else None),
            input_frames=self.input_frames, resampled_input_frames=self.resampled_input_frames,
            submitted_frames=self.submitted_frames, capture_dropped=self.pool.dropped if self.pool else 0,
            input_level=self.input_level, output_level=self.output_level,
            signal_peak_max=dict(self.signal_peak_max), silence_guard=self.silence_guard.snapshot(),
            speaker_focus=self.focus_hops.focus.snapshot() if self.focus_hops else {'enabled': False},
            monitor=self.monitor.snapshot(), monitor_audio_status=self.monitor.callback_status,
            feed_continuity=self.feed_continuity.snapshot(),
            levels_available=self.input_frames > 0 and self.submitted_frames > 0,
            output_near_full_scale_samples=self.output_near_full_scale_samples,
            callback_status=self.callback_status, output_fifo_samples=self.fifo.pending_samples,
            maximum_capture_queue_age_ms=self.maximum_capture_queue_age_ms,
            maximum_core_pending_samples=self.maximum_core_pending_samples,
            stream=self.core.snapshot(), resampling=self.report['resampling'],
            engine=engine.snapshot() if engine else None, audio_sink=sink.snapshot() if sink else None)

    def run(self):
        engine = sink = down = up = None
        streams, defaults_before = [], None
        stage = 'preflight'
        cleanup_errors = []
        try:
            self.emit('state', state='loading', experimental=True)
            self._check_capture()
            self.emit('progress', message='Checking explicit microphone and native Feed route')
            plan = self.backend.preflight(self.config)
            if self.config.monitor_key:
                try:
                    monitor_plan = self.backend.preflight_monitor(self.config.monitor_key)
                    self.monitor.request(self.config.monitor_key, monitor_plan)
                except Exception as exc:
                    self.monitor.reject_initial(self.config.monitor_key, exc)
            defaults_before = self.backend.read_defaults()
            stage = 'model_loading'
            self.emit('progress', message='Validating complete checkpoint and loading fixed-reference CUDA engine')
            with contextlib.redirect_stdout(sys.stderr):
                reference = REFERENCE
                if self.config.reference_id:
                    from voice_studio.personal_voices import load_reference
                    reference = load_reference(self.config.reference_id)
                engine = self.backend.load_engine(reference, self.config.device_index)
            self._check_capture()
            if self.config.speaker_focus:
                stage = 'speaker_focus'
                self.emit('progress', message='正在本机校验声纹并准备说话人分离')
                with contextlib.redirect_stdout(sys.stderr):
                    from voice_studio.speaker_focus import FocusHops, open_focus
                    focus = open_focus(True, f'cuda:{self.config.device_index}')
                    focus.process16(.02 * np.sin(np.arange(1920, dtype=np.float32)*.08))
                    focus.reset()
                    self.focus_hops = FocusHops(focus)
                    del focus
                self.report['preprocessing'] += ' with target speaker extraction and post-model identity mask'
                self._check_capture()
            stage = 'warmup'
            self.emit('progress', message='Completing three full model warmup windows before opening audio')
            warm = np.zeros(38400, dtype=np.float32)
            for _ in range(3):
                self._check_capture()
                tick = self.clock()
                with contextlib.redirect_stdout(sys.stderr):
                    result = engine.convert_window(warm)
                if (not isinstance(result, np.ndarray) or result.dtype != np.dtype('float32')
                        or result.shape != (38400,) or not np.isfinite(result).all()):
                    raise ValueError('Invalid full model warmup output; audio was not opened')
                self.report['warmup']['completed_window_ms'].append((self.clock()-tick)*1000)
                self._check_capture()
            self.report['warmup']['completed'] = True
            del warm, result
            down = self.backend.make_resampler(48000, 16000)
            up = self.backend.make_resampler(16000, 48000)
            self.report['soxr_version'] = getattr(sys.modules.get('soxr'), '__version__', None)
            self.pool = BlockPool(CAPTURE_FRAMES, plan['channels'], count=16)
            def callback(data, count, times, status):
                if status:
                    self.callback_status += 1
                    self.pool.mark_input_gap()
                self.pool.produce_chunk(data, captured_at=self.clock())
            stage = 'opening_audio'
            self._check_capture()
            sink = self.backend.make_sink(plan['sink_spec'], self.cancel)
            sink.start()
            self._check_capture()
            streams, info = self.backend.open_capture(plan, callback, self.cancel)
            self.capture_streams = streams
            self.monitor.start()
            self.report['audio_streams'] = info
            self.report['input_endpoint'] = {k: plan['input_device'].get(k) for k in
                ['index', 'key', 'endpoint_id', 'classification', 'hostapi_name']}
            self.report['sink_spec'] = plan['sink_spec']
            self._check_capture()
            stage = 'running'
            started = last_health = self.clock()
            expected_capture_position = None
            self.emit('state', state='running', experimental=True, engine=engine.snapshot(),
                      reference=self.config.reference_id or 'bundled', audio_streams=info, delivery_verified=False,
                      warmup=self.report['warmup'], block_ms=120,
                      speaker_focus=self.focus_hops.focus.snapshot() if self.focus_hops else {'enabled': False},
                      device=engine.snapshot().get('device', f'cuda:{self.config.device_index}'))
            while True:
                self.backend.pump()
                self._check_capture()
                if self.config.seconds is not None and self.clock()-started >= self.config.seconds:
                    self.request_stop('duration_limit')
                    raise _Cancelled()
                if any(not stream.active for stream in streams):
                    raise RuntimeError('Capture device disconnected')
                sink.check_error()
                self._check_feed(sink)
                item = self.pool.take()
                if item is None:
                    self.cancel.wait(.002)
                    continue
                index, data = item
                try:
                    position = self.pool.sample_positions[index]
                    if expected_capture_position is not None and position != expected_capture_position:
                        raise RuntimeError('Capture sample-position gap')
                    expected_capture_position = position + CAPTURE_FRAMES
                    captured = self.pool.captured_at[index]
                    if captured is not None:
                        self.maximum_capture_queue_age_ms = max(self.maximum_capture_queue_age_ms,
                            max(0., (self.clock()-captured)*1000))
                    mono = data[:, 0] if data.shape[1] == 1 else data.mean(axis=1, dtype=np.float32)
                    if not np.isfinite(mono).all():
                        raise ValueError('Nonfinite microphone input')
                    self.input_level = float(np.max(np.abs(mono)))
                    self.signal_peak_max['capture_mono'] = max(self.signal_peak_max['capture_mono'], self.input_level)
                    if self.cleanup is not None:
                        mono = self.cleanup.apply_input(mono)
                    converted_input = down.resample_chunk(mono, last=False)
                    self.input_frames += len(mono)
                    self._observe_resampler('input', down, len(converted_input))
                    if self.focus_hops:
                        mode = self.requested_speaker_mode
                        if mode and mode != self.focus_hops.focus.mode:
                            self.focus_hops.focus.set_mode(mode)
                        converted_input = self.focus_hops.push(converted_input)
                    if self.core.push(converted_input, sample_position=self.resampled_input_frames):
                        raise RuntimeError('Bounded XVC input window overflow/discontinuity')
                    self.resampled_input_frames += len(converted_input)
                    self.maximum_core_pending_samples = max(self.maximum_core_pending_samples,
                                                            self.core.snapshot()['pending_samples'])
                finally:
                    self.pool.release(index)
                while True:
                    self._check_capture()
                    window = self.core.next_window()
                    if window is None:
                        break
                    tick = self.clock()
                    with contextlib.redirect_stdout(sys.stderr):
                        model_output = engine.convert_window(window.samples)
                    completed_ms = (self.clock()-tick)*1000
                    self.timings.append(completed_ms)
                    self.completed_windows += 1
                    self.over_budget_windows += int(completed_ms > 120)
                    # A callback may report a gap while CUDA is completing.
                    self._check_capture()
                    self._check_feed(sink)
                    output = self.core.accept_output(window, model_output)
                    # Only current + already-captured lookahead drives this
                    # near-digital-silence guard; 2.16s model history is excluded.
                    gated = self.silence_guard.process(window.samples[34560:], output)
                    if self.focus_hops:
                        gated = self.focus_hops.protect(gated)
                    for key, pcm in [('raw_model_full_window', model_output),
                                     ('overlapped_model_hop', output), ('gated_hop', gated)]:
                        self.signal_peak_max[key] = max(self.signal_peak_max[key], float(np.max(np.abs(pcm))))
                    self._check_capture()
                    resampled_output = up.resample_chunk(gated, last=False)
                    self._observe_resampler('output', up, len(resampled_output))
                    self.fifo.push(resampled_output)
                    if len(resampled_output):
                        self.signal_peak_max['resampled_output'] = max(self.signal_peak_max['resampled_output'],
                                                                       float(np.max(np.abs(resampled_output))))
                    while self.fifo.pending_samples >= OUTPUT_FRAMES:
                        self._check_capture()
                        sink.check_error()
                        block = self.fifo.pop()
                        self._check_capture()
                        self._check_feed(sink)
                        if not sink.produce(block):
                            raise _Cancelled()
                        self.submitted_frames += len(block)
                        self.monitor.submit(block)
                        self.output_level = float(np.max(np.abs(block)))
                        self.signal_peak_max['submitted_feed'] = max(self.signal_peak_max['submitted_feed'], self.output_level)
                        self.output_near_full_scale_samples += int(np.count_nonzero(np.abs(block) >= .999))
                if self.clock()-last_health >= .5:
                    self.emit('health', **self._health(engine, sink))
                    last_health = self.clock()
        except (_Cancelled, KeyboardInterrupt) as exc:
            self.request_stop('ctrl_c' if isinstance(exc, KeyboardInterrupt) else 'cancelled')
        except Exception as exc:
            error = dict(stage=stage, type=type(exc).__name__, message=str(exc))
            self.report['errors'].append(error)
            self.emit('error', **error)
            self.request_stop('error')
        finally:
            final_snapshot_errors = []
            try:
                self.report.update(self._health(engine, sink))
            except Exception as exc:
                final_snapshot_errors.append(dict(stage='final_snapshot', type=type(exc).__name__, message=str(exc)))
                self.report['errors'].extend(final_snapshot_errors)
                self.report.update(self._health(None, None))
            self.report['output_fifo_discarded_at_stop'] = self.fifo.pending_samples
            self.report['unpublished_input_samples_at_stop'] = self.core.snapshot()['pending_samples']
            monitor_cleanup = self.monitor.stop()
            self.report['post_stop_monitor'] = monitor_cleanup
            if not monitor_cleanup['cleanup_complete']:
                cleanup_errors.append(dict(resource='monitor', type='MonitorCleanupError',
                    message='Cannot confirm optional monitor closed: ' + '; '.join(monitor_cleanup['cleanup_errors'])))
            # No last=True flush: incomplete future and buffered old speech are discarded.
            for name, closer in [('capture', lambda: self.backend.close_capture(streams)),
                                 ('sink', lambda: sink.close() if sink else None),
                                 ('engine', lambda: engine.close() if engine else None)]:
                try:
                    closer()
                except BaseException as exc:
                    cleanup_errors.append(dict(resource=name, type=type(exc).__name__, message=str(exc)))
            self.core.stop()
            self.focus_hops = None
            self.silence_guard.reset()
            self.fifo.clear()
            for name, resampler in [('input_resampler', down), ('output_resampler', up)]:
                if resampler is not None:
                    try:
                        resampler.clear()
                    except Exception as exc:
                        cleanup_errors.append(dict(resource=name, type=type(exc).__name__, message=str(exc)))
            if defaults_before is not None:
                try:
                    self.report['windows_defaults_unchanged'] = self.backend.read_defaults() == defaults_before
                    if not self.report['windows_defaults_unchanged']:
                        cleanup_errors.append(dict(resource='defaults', type='ChangedDefaults',
                            message='Windows default roles differ from initial readback; no defaults were written by this CLI'))
                except Exception as exc:
                    self.report['windows_defaults_unchanged'] = None
                    cleanup_errors.append(dict(resource='defaults_readback', type=type(exc).__name__, message=str(exc)))
            else:
                self.report['windows_defaults_unchanged'] = None
            self.report.update(status='error' if self.report['errors'] or cleanup_errors else 'stopped',
                stop_reason=self.stop_reason or 'cancelled', cleanup_complete=not cleanup_errors,
                cleanup_errors=cleanup_errors, audio_streams_closed=not any(x.get('resource') == 'capture' for x in cleanup_errors),
                post_stop_stream=self.core.snapshot(), post_stop_silence_guard=self.silence_guard.snapshot())
            for error in cleanup_errors:
                self.emit('error', stage='cleanup', **error)
            for error in final_snapshot_errors:
                self.emit('error', **error)
            self.emit('stopped', **self.report)
        return self.report


def watch_control(stream, request_stop, request_monitor=None, request_speaker_mode=None):
    """Optional QProcess control channel; EOF/stop cancels without terminate()."""
    while True:
        try:
            line = stream.readline()
        except (OSError, ValueError):
            request_stop('stdin_error')
            return
        if not line:
            request_stop('stdin_eof')
            return
        if line.strip().casefold() == 'stop':
            request_stop('stdin_stop')
            return
        if request_monitor is not None or request_speaker_mode is not None:
            try:
                command = json.loads(line)
                if not isinstance(command, dict):
                    continue
                if (request_monitor and command.get('command') == 'monitor'
                        and isinstance(command.get('output_key'), str)):
                    request_monitor(validate_monitor_key(command['output_key']))
                elif (request_speaker_mode and command.get('command') == 'speaker_mode'
                      and command.get('mode') in FILTER_MODES):
                    request_speaker_mode(command['mode'])
            except (ValueError, TypeError):
                pass  # Invalid control data never opens a device or changes Feed.


def main(argv=None, *, backend=None, emit=emit_json, control_stream=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--probe', action='store_true', help='List device metadata only; never load a model or open a stream')
    parser.add_argument('--input-key', help='Explicit resolved physical WASAPI endpoint key')
    parser.add_argument('--sink-json', type=Path, help='Path to a validated audio route descriptor')
    parser.add_argument('--device-index', type=int, default=0)
    parser.add_argument('--monitor-key', help='Optional explicit physical WASAPI output endpoint key')
    parser.add_argument('--reference-id', help='Managed reference ID')
    parser.add_argument('--hum-filter', default='off', choices=('auto','off','50','60'))
    parser.add_argument('--speaker-focus', action='store_true', help='Require an active local speaker profile')
    parser.add_argument('--seconds', type=float)
    parser.add_argument('--control-stdin', action='store_true', help='Cancel on stdin EOF or a stop line; disabled by default')
    parser.add_argument('--report', type=Path, help='Optional metadata-only JSON report; no audio is recorded')
    args = parser.parse_args(argv)
    if not args.probe and (not args.input_key or args.sink_json is None):
        parser.error('Live operation requires both --input-key and --sink-json')
    backend = backend or RealBackend()
    try:
        if args.probe:
            with contextlib.redirect_stdout(sys.stderr):
                devices = backend.probe()
            emit('state', state='probe', devices=devices, audio_streams_opened=False)
            return 0
        if args.sink_json.stat().st_size > 65536:
            raise ValueError('Sink JSON exceeds the bounded descriptor size')
        spec = json.loads(args.sink_json.read_text(encoding='utf-8-sig'))
        config = LiveConfig(args.input_key, spec, args.device_index, args.seconds, args.monitor_key,
                            args.speaker_focus, args.reference_id, args.hum_filter).validate()
        session = LiveSession(config, backend=backend, emit=emit)
        if args.control_stdin:
            threading.Thread(target=watch_control, args=(control_stream or sys.stdin, session.request_stop,
                                                        session.request_monitor, session.request_speaker_mode),
                             name='XVC.Control', daemon=True).start()
        report = session.run()
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf-8')
        return 0 if report['status'] == 'stopped' else 1
    except KeyboardInterrupt:
        emit('stopped', status='stopped', stop_reason='ctrl_c', cleanup_complete=True,
             audio_streams_opened=False)
        return 0
    except Exception as exc:
        emit('error', stage='arguments_or_probe', type=type(exc).__name__, message=str(exc))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
