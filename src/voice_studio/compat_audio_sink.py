"""Original, fixed compatibility driver raw-PCM producer, not native IOCTL.

WriteFile success is submission only: the original driver can discard writes
without a capture consumer or when its ring is full. No delivery/latency claim
can be inferred from these counters. No device settings/install changes here.
"""
from __future__ import annotations
from collections import deque
import ctypes as ct
import os
import threading
import time

from .audio_streams import AudioStreamCleanupError, AudioStreamOpenCancelled
from .compat_audio_descriptor import (DESCRIPTOR, DESCRIPTOR_ID, SINK_KIND, normalize_sink,
    VerifiedCompatIdentity, verify_compat_identity)
from .voxmod_audio_protocol import encode_pcm16le
from .win_audio_schedule import WindowsAudioSchedule

FRAMES = 480
BLOCK_ALIGN = 4
PACKET_BYTES = FRAMES * BLOCK_ALIGN
PERIOD = .01
_cleanup_failed = False


def _validate_identity(identity):
    if (not isinstance(identity, VerifiedCompatIdentity) or not identity.instance_id
            or identity.descriptor_id != DESCRIPTOR_ID or identity.package_hash != DESCRIPTOR.package_hash):
        raise ValueError('必须核验固定兼容驱动身份后才能打开输出')


class WindowsRawPcmTransport:
    """One writer thread, fixed DOS target, raw PCM only, no arbitrary IOCTL."""
    def __init__(self, identity):
        _validate_identity(identity)
        if os.name != 'nt':
            raise OSError('兼容声卡仅支持 Windows')
        self.identity = identity
        self.handle = self.thread_handle = self.mutex = None
        self.mutex_owned = False
        self.lock = threading.RLock()
        self.k = ct.WinDLL('kernel32.dll', use_last_error=True, winmode=0x800)
        handle, u32, pointer, boolean = ct.c_void_p, ct.c_uint32, ct.c_void_p, ct.c_int32
        definitions = {
            'CreateFileW': ([ct.c_wchar_p, u32, u32, pointer, u32, u32, handle], handle),
            'WriteFile': ([handle, pointer, u32, ct.POINTER(u32), pointer], boolean),
            'CloseHandle': ([handle], boolean), 'GetCurrentThreadId': ([], u32),
            'OpenThread': ([u32, boolean, u32], handle), 'CancelSynchronousIo': ([handle], boolean),
            'QueryDosDeviceW': ([ct.c_wchar_p, ct.c_wchar_p, u32], u32),
            'CreateMutexW': ([pointer, boolean, ct.c_wchar_p], handle),
            'WaitForSingleObject': ([handle, u32], u32), 'ReleaseMutex': ([handle], boolean),
        }
        for name, (args, result) in definitions.items():
            method = getattr(self.k, name); method.argtypes = args; method.restype = result

    def _check_target(self):
        buffer = ct.create_unicode_buffer(4096)
        size = self.k.QueryDosDeviceW('DubbingAIAudioFeed', buffer, len(buffer))
        if not size:
            raise ct.WinError(ct.get_last_error())
        targets = buffer[:size].rstrip('\0').split('\0')
        if targets != [r'\Device\DubbingAIAudioFeed']:
            raise ValueError('兼容声卡 Feed 设备链接身份变化，未写入音频')

    def open(self):
        if self.handle or self.mutex:
            raise RuntimeError('兼容声卡输出已打开')
        try:
            self.mutex = self.k.CreateMutexW(None, False, r'Global\VoxMod-DubbingAIAudio-Producer-v1')
            if not self.mutex:
                raise ct.WinError(ct.get_last_error())
            result = self.k.WaitForSingleObject(self.mutex, 0)
            if result not in (0, 0x80):
                raise OSError('兼容声卡输出已被另一声域会话占用，或无法确认写入锁')
            self.mutex_owned = True
            self._check_target()
            self.thread_handle = self.k.OpenThread(1, False, self.k.GetCurrentThreadId())
            if not self.thread_handle:
                raise ct.WinError(ct.get_last_error())
            self.handle = self.k.CreateFileW(DESCRIPTOR.device_path, 0x40000000, 0, None, 3, 0, None)
            if self.handle in (None, ct.c_void_p(-1).value):
                self.handle = None
                raise ct.WinError(ct.get_last_error())
            self._check_target()
        except BaseException:
            self.close()
            raise

    def write(self, data):
        if not self.handle or not isinstance(data, bytes) or not 0 < len(data) <= PACKET_BYTES or len(data) % BLOCK_ALIGN:
            raise ValueError('兼容声卡仅允许最多 10 ms 的整帧 PCM 写入')
        source = ct.create_string_buffer(data, len(data)); count = ct.c_uint32()
        if not self.k.WriteFile(self.handle, source, len(data), ct.byref(count), None):
            raise ct.WinError(ct.get_last_error())
        return count.value

    def cancel(self):
        with self.lock:
            if self.thread_handle and not self.k.CancelSynchronousIo(self.thread_handle):
                error = ct.get_last_error()
                if error != 1168:
                    raise ct.WinError(error)

    def close(self):
        errors = []
        with self.lock:
            for attribute in ('handle', 'thread_handle'):
                value = getattr(self, attribute)
                if value:
                    if self.k.CloseHandle(value):setattr(self, attribute, None)
                    else:errors.append(attribute + '_close_failed')
            if self.mutex_owned:
                if self.k.ReleaseMutex(self.mutex):self.mutex_owned = False
                else:errors.append('mutex_release_failed')
            if self.mutex and not self.mutex_owned:
                if self.k.CloseHandle(self.mutex):self.mutex = None
                else:errors.append('mutex_close_failed')
        if errors:
            raise AudioStreamCleanupError('兼容输出未确认完整关闭：' + ','.join(errors))


class CompatAudioSink:
    def __init__(self, spec, *, block_frames=11520, cancellation=None,
                 identity_validator=verify_compat_identity, transport_factory=WindowsRawPcmTransport,
                 scheduling_factory=WindowsAudioSchedule, clock=time.perf_counter,
                 startup_timeout=5., close_timeout=2.):
        self.spec = normalize_sink(spec)
        if type(block_frames) is not int or not 1 <= block_frames <= 48000:
            raise ValueError('兼容输出块长度无效')
        self.max_bytes = min(max(block_frames * 2, FRAMES * 20), 48000) * BLOCK_ALIGN
        self.identity_validator, self.transport_factory = identity_validator, transport_factory
        self.scheduling_factory, self.clock = scheduling_factory, clock
        self.startup_timeout, self.close_timeout = startup_timeout, close_timeout
        self.external_cancel = cancellation
        self.cancel_event, self.started = threading.Event(), threading.Event()
        self.lock = threading.RLock(); self.queue = deque(); self.offset = self.queued_bytes = 0
        self.submitted_bytes = self.write_calls = self.dropped = self.dropped_frames = self.underruns = 0
        self.underrun_frames = self.startup_silence_frames = self.late_ticks = self.missed_ticks = 0
        self.has_live_audio = self.starved = False
        self.thread = self.transport = self.schedule = None
        self.lifecycle_lock = threading.Lock()
        self._resources_closing = False
        self.error = self.cleanup_error = None
        self.latency = None

    def _cancelled(self):
        return self.cancel_event.is_set() or bool(self.external_cancel and self.external_cancel.is_set())

    @property
    def active(self):
        return bool(self.thread and self.thread.is_alive() and self.started.is_set() and not self._cancelled() and self.error is None)

    def start(self):
        if _cleanup_failed:
            raise AudioStreamCleanupError('先前兼容输出未确认释放，请重启客户端')
        if self.thread is not None:
            raise RuntimeError('兼容声卡输出已启动')
        if self._cancelled():
            raise AudioStreamOpenCancelled('已取消兼容声卡输出')
        self.thread = threading.Thread(target=self._run, name='VoxMod.CompatAudio', daemon=True)
        self.thread.start()
        deadline = time.monotonic() + self.startup_timeout
        while not self.started.wait(.02):
            if self._cancelled() or time.monotonic() >= deadline:
                self.close()
                raise AudioStreamOpenCancelled('兼容输出已取消或启动超时')
        if self.error is not None:
            self.close()
            raise self.error

    def produce(self, audio):
        data = encode_pcm16le(audio)
        if len(data) > self.max_bytes:
            raise ValueError('兼容输出块超过有界队列')
        with self.lock:
            if self.error:raise RuntimeError('兼容声卡输出已中断：' + str(self.error))
            if self._cancelled():return False
            discard = max(0, self.queued_bytes + len(data) - self.max_bytes)
            if discard:
                self._take(discard); self.dropped += 1; self.dropped_frames += discard // BLOCK_ALIGN
            if data:self.queue.append(data); self.queued_bytes += len(data)
        return True

    def _take(self, count):
        result = bytearray()
        while count and self.queue:
            data = self.queue[0]; size = min(count, len(data) - self.offset)
            result.extend(data[self.offset:self.offset + size]); self.offset += size; self.queued_bytes -= size; count -= size
            if self.offset == len(data):self.queue.popleft(); self.offset = 0
        return bytes(result)

    def _packet(self):
        data = self._take(PACKET_BYTES)
        if data:self.has_live_audio = True; self.starved = False
        missing = (PACKET_BYTES - len(data)) // BLOCK_ALIGN
        if missing:
            if self.has_live_audio:
                self.underrun_frames += missing
                if not self.starved:self.underruns += 1
                self.starved = True
            else:self.startup_silence_frames += missing
        return data + b'\0' * (PACKET_BYTES - len(data))

    def _write_packet(self, transport, data):
        offset = 0
        while offset < len(data) and not self._cancelled():
            written = transport.write(data[offset:])
            if type(written) is not int or not 0 < written <= len(data) - offset or written % BLOCK_ALIGN:
                raise OSError('兼容声卡写入返回无进展、越界或非整帧长度')
            offset += written
            with self.lock:self.submitted_bytes += written; self.write_calls += 1

    def _run(self):
        transport = schedule = None
        try:
            identity = self.identity_validator(self.spec)
            _validate_identity(identity)
            if self._cancelled():raise AudioStreamOpenCancelled('已取消兼容声卡输出')
            transport = self.transport_factory(identity); self.transport = transport; transport.open()
            schedule = self.scheduling_factory(self.cancel_event, clock=self.clock); self.schedule = schedule; schedule.open()
            self.started.set(); deadline = self.clock()
            while not self._cancelled():
                with self.lock:data = self._packet()
                self._write_packet(transport, data)
                deadline += PERIOD
                remaining = deadline - self.clock()
                if remaining < 0:
                    with self.lock:self.late_ticks += 1; self.missed_ticks += int(-remaining / PERIOD)
                    # Never catch up a backlog by bursting old packets.
                    deadline = self.clock() + PERIOD
                schedule.wait_until(deadline)
        except BaseException as error:
            self.error = error
        finally:
            self.started.set()
            with self.lifecycle_lock:self._resources_closing = True
            if transport:
                try:transport.close()
                except BaseException as error:self.cleanup_error = error
            if schedule:
                try:schedule.close()
                except BaseException as error:self.cleanup_error = error
            with self.lock:self.queue.clear(); self.offset = self.queued_bytes = 0

    def health_counters(self):
        # No consumer telemetry exists in this original protocol. Queue silence
        # is diagnostic, not proven audible loss or neural compute overload.
        return dict(underruns=0, dropped=0, underrun_frames=0)

    def check_error(self):
        if self.error is not None:raise RuntimeError('兼容声卡输出已中断：' + str(self.error))
        if self.cleanup_error is not None:raise AudioStreamCleanupError(str(self.cleanup_error))

    def abort(self):
        self.close()

    def close(self):
        global _cleanup_failed
        self.cancel_event.set()
        with self.lock:self.queue.clear(); self.offset = self.queued_bytes = 0
        with self.lifecycle_lock:
            if not self._resources_closing:
                if self.schedule:
                    try:self.schedule.cancel()
                    except Exception as error:self.cleanup_error = error
                if self.transport:
                    try:self.transport.cancel()
                    except Exception as error:self.cleanup_error = error
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(self.close_timeout)
            if self.thread.is_alive():
                _cleanup_failed = True
                raise AudioStreamCleanupError('兼容输出线程尚未退出；不会另开其他通道，请重启客户端')
        if self.cleanup_error is not None:
            _cleanup_failed = True
            raise AudioStreamCleanupError(str(self.cleanup_error))

    def snapshot(self):
        scheduling = self.schedule.snapshot() if self.schedule else dict(mmcss=False, high_resolution_timer=False)
        with self.lock:
            return dict(kind=SINK_KIND, descriptor_id=DESCRIPTOR_ID, protocol_schema='fixed-raw-pcm16le-v1',
                        submitted_bytes=self.submitted_bytes, write_calls=self.write_calls,
                        accepted_bytes=None, capture_verified_bytes=None, consumer_present=None,
                        signal_verified=False, delivery_status='unverified_waiting_capture_consumer',
                        queued_ms=self.queued_bytes / BLOCK_ALIGN / 48,
                        dropped=self.dropped, dropped_frames=self.dropped_frames, underruns=self.underruns,
                        underrun_frames=self.underrun_frames, startup_silence_ms=self.startup_silence_frames / 48,
                        late_ticks=self.late_ticks, missed_ticks=self.missed_ticks,
                        mmcss=scheduling['mmcss'], high_resolution_timer=scheduling['high_resolution_timer'],
                        scheduling=scheduling, callback_frames=FRAMES, sample_rate=48000)
