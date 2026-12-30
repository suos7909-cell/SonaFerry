"""Bounded optional playback of already-processed RVC stereo PCM.

Device lifecycle is isolated from inference and owns its Windows MTA apartment.
This module never selects a model, captures source audio, records or uploads.
"""
from __future__ import annotations

from collections import deque
import contextlib
import sys
import threading
import time

import numpy as np

from .audio_pool import BlockPool, rvc_playback_reserve
from .audio_latency import map_callback_time
from .audio_streams import open_audio_streams, close_audio_streams


def validate_output_key(key):
    if (not isinstance(key, str) or len(key) > 4096
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in key)):
        raise ValueError('耳返设备标识无效，请重新选择明确的实体输出')
    return key


class WasapiMonitorBackend:
    def __init__(self, sd, device_provider, *, excluded_device=None):
        self.sd, self.device_provider = sd, device_provider
        self.excluded_device = excluded_device

    @contextlib.contextmanager
    def monitor_context(self):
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
        result = int(ole.CoInitializeEx(None, 0))
        if result not in (0, 1):
            raise RuntimeError(f'Windows 耳返线程 MTA 初始化失败 (HRESULT 0x{result & 0xffffffff:08X})')
        state.update(kind='windows-com-mta', initialized=True, hresult=result)
        try:
            yield state
        finally:
            if state.get('streams_closed', True):
                ole.CoUninitialize()
                state['released'] = True
            else:
                state['release_deferred_due_to_open_streams'] = True

    def preflight_monitor(self, key):
        from .runtime import choose_device
        validate_output_key(key)
        device = choose_device(self.device_provider(), key, 'output')
        if (type(device.get('index')) is not int or device['index'] < 0
                or device.get('classification') != 'physical' or device.get('virtual') is True
                or device.get('identity_status') != 'resolved'
                or device.get('hostapi_name') != 'Windows WASAPI'
                or type(device.get('endpoint_flow')) is not int or device['endpoint_flow'] != 0
                or type(device.get('endpoint_state')) is not int or device['endpoint_state'] != 1
                or device.get('endpoint_loopback') is True or not device.get('endpoint_id')):
            raise ValueError('耳返请选择已核验的活动实体 WASAPI 耳机或扬声器')
        excluded = self.excluded_device
        if excluded and (device['index'] == excluded.get('index')
                or device['endpoint_id'] == excluded.get('endpoint_id')):
            raise ValueError('耳返请选择与主输出独立的实体耳机或扬声器')
        extra = self.sd.WasapiSettings(auto_convert=True)
        self.sd.check_output_settings(device=device['index'], channels=2, samplerate=48000,
            dtype='float32', extra_settings=extra)
        return dict(output_device=device, extra=extra)

    def open_monitor(self, plan, callback, cancellation):
        specs = [dict(name='monitor', kind='OutputStream', kwargs=dict(
            device=plan['output_device']['index'], channels=2, samplerate=48000,
            blocksize=960, dtype='float32', callback=callback, extra_settings=plan['extra']))]
        return open_audio_streams(self.sd, specs, cancellation)

    def close_monitor(self, streams):
        close_audio_streams(streams)


class ProcessedMonitor:
    """Optional CPU playback owner. Never blocks inference on device operations.

    Only this lifecycle thread opens/closes output. The stdin thread queues a
    latest intent; inference queues at most one processed stereo block.
    Playback overflow disables this branch, aborts its stream, then clears PCM.
    """
    def __init__(self, backend, frames, cancellation, emit):
        if type(frames) is not int or not 1 <= frames <= 48000:
            raise ValueError("Invalid processed monitor block size")
        self.frames = frames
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
        self._requested_key = ''
        self._owner_failed = False
        self._fault = None
        self._playback_events = deque(maxlen=256)
        self.playback_events_dropped = 0
        self.callback_status = self.published_frames = self.submitted_frames = 0
        self.dropped_blocks = self.discarded_frames = self.underruns = 0
        self.startup_underruns = 0
        self.pool_dropped = self.switches = 0
        self.cleanup_errors = deque(maxlen=16)
        self.warnings = deque(maxlen=16)
        self.stream_info = None

    def _announce(self, state, message=None, *, output_key=None):
        self.state = state
        if state in {'failed', 'disconnected'} and message:
            self.warnings.append(message)
        data = dict(state=state, output_key=self.output_key if output_key is None else output_key,
                    owned_output_key=self.output_key, device=self.device)
        if message:
            data['message'] = message
        self.emit('monitor', **data)

    def reject_initial(self, key, error):
        self.output_key = key
        self._announce('failed', '耳返预检失败，变声输出继续：' + str(error))

    def request(self, key, plan=None):
        validate_output_key(key)
        self._requested_key = key
        if (self._stop.is_set() or self._owner_failed
                or self._thread is not None and not self._thread.is_alive()):
            self._announce('failed', '耳返线程已结束，请停止后重新开始变声', output_key=key)
            return False
        with self._lock:
            self._commands.clear()  # Latest user intent supersedes stale toggles.
            self._intent_generation += 1
            self._commands.append((key, plan, self._intent_generation))
        self._wake.set()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name='RVC.Monitor', daemon=True)
            self._thread.start()

    def produce(self, block, *, timing=None):
        if (not isinstance(block, np.ndarray) or block.dtype != np.dtype('float32')
                or block.shape != (self.frames, 2) or not np.isfinite(block).all()):
            raise ValueError('Monitor accepts only the finite stereo float32 processed block at the configured size')
        with self._lock:
            if not self._render_enabled or self._stop.is_set():
                return False
            if self._pcm:
                self.dropped_blocks += len(self._pcm)+1
                self.discarded_frames += (len(self._pcm)+1)*self.frames
                self._pcm.clear()
                self._render_enabled = False  # Next callback emits zero, not stale queued speech.
                self._fault = '耳返提交积压，已丢弃旧监听数据；变声输出继续'
            else:
                self._pcm.append((block.copy(), timing))
                self.submitted_frames += len(block)
        self._wake.set()
        return True

    def _close_active(self):
        self._render_enabled = False
        with self._lock:
            self.discarded_frames += len(self._pcm)*self.frames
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
            self._collect_playback(pool)
            self.underruns += pool.underruns
            self.startup_underruns += pool.startup_underruns
            self.pool_dropped += pool.dropped
            self.discarded_frames += len(pool.ready)*self.frames
            if pool._output_index is not None:
                self.discarded_frames += self.frames-pool._output_offset
            pool.clear()  # Only after the callback's stream is confirmed closed.
        self.pool, self.streams = None, []
        self._blocked = False
        return True

    def _fail(self, message, state='failed', *, output_key=None):
        closed = self._close_active()
        self._announce(state if closed else 'failed', message, output_key=output_key)

    def _apply(self, key, plan, intent_generation):
        if key == self.output_key and self._render_enabled:
            self._announce('running')
            return
        if not self._close_active():
            self._announce('failed', '无法确认旧耳返设备已关闭，暂不打开替代设备；变声输出继续', output_key=key)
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
            pool = BlockPool(self.frames, 2, count=2, playback_reserve_frames=rvc_playback_reserve(self.frames),
                             fade_frames=240)
            self.pool = pool
            self._generation += 1
            generation = self._generation
            def callback(output, count, times, status):
                if status:
                    self.callback_status += 1
                if self._render_enabled and generation == self._generation:
                    host_now = time.perf_counter()
                    pool.render_chunk(output, rendered_at=host_now,
                        dac_at=map_callback_time(times, 'outputBufferDacTime', host_now))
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
            self._owner_failed = True
            self.thread_context['error'] = str(exc)
            if self.thread_context.get('initialized') and not self.thread_context.get('released'):
                self._context_cleanup_error = True
                self.cleanup_errors.append('Monitor thread context cleanup: ' + str(exc))
            self._fail('耳返线程初始化或释放异常，变声输出继续：' + str(exc), output_key=self._requested_key)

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
                    item = self._pcm.popleft() if self._pcm else None
                if self.pool is not None:
                    self._collect_playback(self.pool)
                if item is not None and self._render_enabled:
                    block, timing = item
                    if not self.pool.produce(block, timing=timing):
                        self.dropped_blocks += 1
                        self.discarded_frames += self.frames
                        self._fail('耳返播放池已满，已停止并清空旧监听数据；变声输出继续')
                    else:
                        self.published_frames += len(block)
        except Exception as exc:
            self._fail('耳返支路异常，变声输出继续：' + str(exc))
        finally:
            self._close_active()

    @property
    def enabled(self):
        return self._render_enabled

    @property
    def dropped(self):
        return self.dropped_blocks

    def _collect_playback(self, pool):
        events = pool.drain_playback_events()
        with self._lock:
            for event in events:
                if len(self._playback_events) == self._playback_events.maxlen:
                    self.playback_events_dropped += 1
                else:
                    self._playback_events.append(event)

    def drain_playback_events(self):
        with self._lock:
            events = list(self._playback_events)
            self._playback_events.clear()
        return events

    def snapshot(self):
        pool = self.pool
        with self._lock:
            pending = len(self._pcm)*self.frames
            commands = len(self._commands)
        if pool is not None:
            pending += len(pool.ready)*self.frames
            if pool._output_index is not None:
                pending += self.frames-pool._output_offset
        startup = self.startup_underruns + (pool.startup_underruns if pool else 0)
        total = self.underruns + (pool.underruns if pool else 0)
        return dict(state=self.state, enabled=self._render_enabled, output_key=self.output_key,
            requested_output_key=self._requested_key,
            device=self.device, submitted_frames=self.submitted_frames, published_frames=self.published_frames,
            pending_frames=pending, control_queue_commands=commands,
            maximum_control_queue_commands=1, maximum_publish_queue_frames=self.frames,
            playback_pool_capacity_frames=self.frames*2,
            playback_reserve_frames=rvc_playback_reserve(self.frames),
            playback_reserve_ms=rvc_playback_reserve(self.frames)/48,
            inference_block_frames=self.frames, playback_events_dropped=self.playback_events_dropped,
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
        if not self._blocked and not self.streams:
            self.state = 'disabled'
        return self.snapshot()
