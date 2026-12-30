"""VoxMod-only, acknowledged Windows-v1 audio output; draft stays unavailable.

Device paths come only from a fresh installed-package/interface verifier. IPC
cannot select a path, IOCTL, owner, generation or format. No capture stream,
default-device change, driver install or alternative transport exists here.
"""
from __future__ import annotations
from collections import deque
import ctypes as ct
from dataclasses import dataclass
import os
import threading
import time

from .audio_streams import AudioStreamCleanupError, AudioStreamOpenCancelled
from .voxmod_audio_descriptor import (DESCRIPTOR, SINK_KIND, DESCRIPTOR_ID, FEED_INTERFACE_GUID,
    normalize_sink, require_wire_descriptor, validate_capture, driver_node)
from . import voxmod_audio_protocol as wire
from .win_audio_schedule import WindowsAudioSchedule

_cleanup_failed = False


@dataclass(frozen=True)
class VerifiedInterface:
    path: str
    instance_id: str
    descriptor_id: str
    package_sha256: str


def verify_native_identity(spec, descriptor=DESCRIPTOR):
    require_wire_descriptor(descriptor)
    from .audio_hardware import windows_audio_endpoints
    from .voxmod_driver_install import verify_installed_driver_identity
    proof = verify_installed_driver_identity()
    if (not isinstance(proof, dict) or proof.get('verified') is not True or proof.get('catalog_trusted') is not True
            or proof.get('descriptor_id') != DESCRIPTOR_ID or proof.get('package_sha256') != descriptor.package_sha256
            or proof.get('driver_version') != descriptor.driver_version
            or str(proof.get('hardware_id', '')).casefold() != descriptor.hardware_id.casefold()
            or str(proof.get('service', '')).casefold() != descriptor.service.casefold()):
        raise ValueError('声域独立驱动签名包、已安装文件或接口身份尚未核验')
    row = validate_capture(spec, windows_audio_endpoints(), descriptor)
    node = driver_node(row, descriptor)
    instance = str(node.get('instance_id') or node.get('pnp_instance_id') or '')
    if not instance or instance.casefold() != str(proof.get('instance_id', '')).casefold():
        raise ValueError('声域捕获端点与已核验驱动实例不一致')
    identity = VerifiedInterface(proof.get('interface_path'), instance, DESCRIPTOR_ID, descriptor.package_sha256)
    _validate_interface(identity, descriptor)
    return identity


def _validate_interface(identity, descriptor):
    if (not isinstance(identity, VerifiedInterface) or identity.descriptor_id != DESCRIPTOR_ID
            or identity.package_sha256 != descriptor.package_sha256 or not identity.instance_id
            or not isinstance(identity.path, str) or not identity.path.startswith('\\\\?\\')
            or any(ord(c) < 32 for c in identity.path) or len(identity.path) > 4096
            or not identity.path.casefold().endswith(FEED_INTERFACE_GUID.casefold() + '\\voxmodfeed')):
        raise ValueError('必须使用当前声域驱动实例注册且已核验的自有设备接口')


class WindowsIoctlTransport:
    """One owned synchronous handle; all protocol operations on its writer thread."""
    def __init__(self, identity, *, descriptor=DESCRIPTOR):
        require_wire_descriptor(descriptor)
        _validate_interface(identity, descriptor)
        if os.name != 'nt':
            raise OSError('声域独立声卡仅支持Windows')
        self.identity, self.descriptor = identity, descriptor
        self.handle = self.thread_handle = None
        self.generation = self.sequence = 0
        self.acquired = self.running = False
        self.handle_lock = threading.RLock()
        self.k = ct.WinDLL('kernel32.dll', use_last_error=True, winmode=0x800)
        handle, u32, pointer, boolean = ct.c_void_p, ct.c_uint32, ct.c_void_p, ct.c_int32
        definitions = {
            'CreateFileW': ([ct.c_wchar_p,u32,u32,pointer,u32,u32,handle], handle),
            'DeviceIoControl': ([handle,u32,pointer,u32,pointer,u32,ct.POINTER(u32),pointer], boolean),
            'CloseHandle': ([handle], boolean), 'GetCurrentThreadId': ([],u32),
            'OpenThread': ([u32,boolean,u32],handle), 'CancelSynchronousIo': ([handle],boolean),
        }
        for name,(args,result) in definitions.items():
            method=getattr(self.k,name);method.argtypes=args;method.restype=result

    def transact(self, code, data, output_size):
        sizes = {wire.IOCTL_GET_CAPS:(0,32), wire.IOCTL_GET_STATS:(0,112),
                 **{value:(32,32) for value in wire.SESSION_IOCTLS}}
        if code == wire.IOCTL_SUBMIT:
            valid = (isinstance(data,bytes) and 32 < len(data) <= 32+wire.WIRE_MAX_SUBMIT_FRAMES*wire.BLOCK_ALIGN
                     and (len(data)-32)%wire.BLOCK_ALIGN == 0 and output_size == 64)
        else:
            valid = isinstance(data,bytes) and (len(data),output_size) == sizes.get(code)
        if not self.handle or not valid:
            raise wire.ProtocolError('Unapproved independent audio control operation')
        incoming=ct.create_string_buffer(data,len(data)) if data else None
        outgoing=ct.create_string_buffer(output_size);returned=ct.c_uint32()
        if not self.k.DeviceIoControl(self.handle,code,incoming,len(data),outgoing,output_size,ct.byref(returned),None):
            raise ct.WinError(ct.get_last_error())
        if returned.value != output_size:
            raise wire.ProtocolError('Independent audio control returned a short/oversized reply')
        return outgoing.raw

    def _session(self, code):
        reply=self.transact(code,wire.encode_session_command(self.generation),32)
        self.generation=wire.decode_session_reply(reply,previous_generation=self.generation)
        self.sequence=0

    def open(self):
        if self.handle:raise RuntimeError('声域独立输出已打开')
        self.thread_handle=self.k.OpenThread(1,False,self.k.GetCurrentThreadId())
        if not self.thread_handle:raise ct.WinError(ct.get_last_error())
        # Per-file ownership is established by ACQUIRE in the driver. Sharing
        # handles permits independent diagnostics without sharing producer rights.
        self.handle=self.k.CreateFileW(self.identity.path,0xC0000000,3,None,3,0x80,None)
        if self.handle in (None,ct.c_void_p(-1).value):
            self.handle=None
            try:raise ct.WinError(ct.get_last_error())
            finally:self.close()
        try:
            self.capabilities=wire.decode_wire_capabilities(self.transact(wire.IOCTL_GET_CAPS,b'',32))
            self._session(wire.IOCTL_ACQUIRE);self.acquired=True
            self._session(wire.IOCTL_START);self.running=True
        except BaseException:
            self.close();raise

    def submit(self, pcm):
        if not self.running:raise wire.ProtocolError('Independent producer is stopped')
        request=wire.encode_wire_submit(pcm,sequence=self.sequence,generation=self.generation)
        reply=wire.decode_wire_submit_reply(self.transact(wire.IOCTL_SUBMIT,request,64),
            generation=self.generation,sequence=self.sequence,sent_frames=len(pcm)//wire.BLOCK_ALIGN)
        if reply.status not in (wire.Status.OK,wire.Status.QUEUE_FULL):
            raise wire.ProtocolError('Independent producer rejected packet: '+reply.status.name)
        self.sequence=reply.next_sequence
        return reply

    def stats(self):
        result=wire.decode_wire_stats(self.transact(wire.IOCTL_GET_STATS,b'',112),
            generation=self.generation,next_sequence=self.sequence)
        if result.flags & 8 or result.flags & 3 != 3:
            raise OSError('声域独立驱动已停止、挂起或移除')
        return result

    def cancel(self):
        # Only the real thread handle opened for this owned writer is cancelled.
        with self.handle_lock:
            if self.thread_handle and not self.k.CancelSynchronousIo(self.thread_handle):
                error = ct.get_last_error()
                if error != 1168:  # ERROR_NOT_FOUND: this writer has no pending I/O.
                    raise ct.WinError(error)

    def close(self):
        errors=[]
        if self.handle:
            for code,flag in ((wire.IOCTL_STOP,'running'),(wire.IOCTL_RELEASE,'acquired')):
                if getattr(self,flag):
                    try:self._session(code);setattr(self,flag,False)
                    except Exception as error:errors.append(type(error).__name__)
            with self.handle_lock:
                if self.k.CloseHandle(self.handle):self.handle=None
                else:errors.append('handle_close_failed')
        with self.handle_lock:
            if self.thread_handle:
                if self.k.CloseHandle(self.thread_handle):self.thread_handle=None
                else:errors.append('thread_handle_close_failed')
        self.running=self.acquired=False
        if errors:raise AudioStreamCleanupError('声域独立输出未确认完整关闭：'+','.join(errors))


class VoxModAudioSink:
    """Bounded producer queue with acknowledged atomic ten-millisecond packets."""
    def __init__(self, spec, *, block_frames=11520, cancellation=None, descriptor=DESCRIPTOR,
                 transport_factory=WindowsIoctlTransport, identity_validator=verify_native_identity,
                 clock=time.perf_counter,startup_timeout=5.,close_timeout=2.,
                 scheduling_factory=WindowsAudioSchedule,playback_reserve_frames=1920):
        self.spec=normalize_sink(spec)
        if self.spec is None or type(block_frames) is not int or not 1 <= block_frames <= 48000:
            raise ValueError('声域独立输出配置无效')
        if (type(playback_reserve_frames) is not int or not 0 <= playback_reserve_frames <= 3840
                or playback_reserve_frames % wire.WIRE_MAX_SUBMIT_FRAMES):
            raise ValueError('声域播放保护缓冲必须为 0 至 80 ms 的整包帧数')
        self.descriptor=descriptor;self.transport_factory=transport_factory;self.identity_validator=identity_validator
        self.clock=clock;self.startup_timeout=startup_timeout;self.close_timeout=close_timeout
        self.scheduling_factory=scheduling_factory;self.schedule=None;self.stats_queries=0
        self.max_bytes=min(max(block_frames*2,wire.WIRE_MAX_SUBMIT_FRAMES*20),48000)*wire.BLOCK_ALIGN
        self.external_cancel=cancellation;self.cancel_event=threading.Event();self.started=threading.Event()
        self.lock=threading.RLock();self.queue=deque();self.offset=self.queued_bytes=0
        self.lifecycle_lock=threading.Lock();self._resources_closing=False
        self.submitted_bytes=self.accepted_bytes=self.write_calls=self.dropped_frames=self.dropped=self.underruns=0
        # The inference producer publishes whole blocks; the writer drains
        # ten-ms packets. A short, fixed reserve absorbs arrival jitter without
        # inflating the inference block or accumulating an unbounded queue.
        self.playback_reserve_frames=playback_reserve_frames
        self._reserve_remaining=0;self._playback_armed=True;self._has_live_audio=False
        self._starved=self._health_starved=False
        self._starved_frames=0
        self.startup_silence_frames=self.reserve_silence_frames=self.underrun_frames=0
        self.health_underruns=self.health_underrun_frames=self.health_dropped=0
        self.driver_queued_frames=self.driver_consumed_frames=self.driver_flags=0
        self.driver_dropped_stale_frames=self.driver_late_dpc_count=0
        self.driver_silence_frames = self.driver_rejected_overflow_frames = None
        self.late_ticks=self.missed_ticks=0;self.thread=self.transport=None;self.error=self.cleanup_error=None
        self.latency=None

    def _cancelled(self):
        return self.cancel_event.is_set() or bool(self.external_cancel and self.external_cancel.is_set())

    @property
    def active(self):
        return bool(self.thread and self.thread.is_alive() and self.started.is_set() and not self._cancelled() and self.error is None)

    def start(self):
        # No thread, identity collector, WinDLL or device is touched for draft.
        require_wire_descriptor(self.descriptor)
        if _cleanup_failed:raise AudioStreamCleanupError('先前独立输出未确认释放，请重启客户端')
        if self.thread is not None:raise RuntimeError('声域独立输出已启动')
        if self._cancelled():raise AudioStreamOpenCancelled('已取消声域独立输出')
        self.thread=threading.Thread(target=self._run,name='VoxMod.NativeAudio',daemon=True);self.thread.start()
        deadline=time.monotonic()+self.startup_timeout
        while not self.started.wait(.02):
            if self._cancelled() or time.monotonic()>=deadline:
                self.close();raise AudioStreamOpenCancelled('声域独立输出已取消或启动超时')
        if self.error is not None:
            self.close();raise self.error

    def produce(self, audio):
        data=wire.encode_pcm16le(audio)
        if len(data)>self.max_bytes:raise ValueError('声域独立输出块超过有界队列')
        with self.lock:
            if self.error:raise RuntimeError('声域独立输出已中断：'+str(self.error))
            if self._cancelled():return False
            discard=max(0,self.queued_bytes+len(data)-self.max_bytes)
            if discard:
                self._take(discard);self.dropped+=1;self.dropped_frames+=discard//wire.BLOCK_ALIGN
                if self._has_live_audio and self.driver_flags&4:self.health_dropped+=1
            if data:self.queue.append(data);self.queued_bytes+=len(data)
        return True

    def _take(self,count):
        result=bytearray()
        while count and self.queue:
            data=self.queue[0];size=min(count,len(data)-self.offset)
            result.extend(data[self.offset:self.offset+size]);self.offset+=size;self.queued_bytes-=size;count-=size
            if self.offset==len(data):self.queue.popleft();self.offset=0
        return bytes(result)

    def _next_packet(self):
        """Called under lock; distinguish silence priming from lost live PCM.

        No game/OBS capture consumer is a supported waiting state. Counters for
        that state remain diagnostic; they cannot assert audible packet loss or
        trigger the worker's compute-overload watchdog.
        """
        frames=wire.WIRE_MAX_SUBMIT_FRAMES
        if self.queued_bytes and self._playback_armed:
            self._reserve_remaining=self.playback_reserve_frames
            self._playback_armed=False
        reserved=min(frames,self._reserve_remaining)
        self._reserve_remaining-=reserved
        self.reserve_silence_frames+=reserved
        data=self._take((frames-reserved)*wire.BLOCK_ALIGN)
        source_frames=len(data)//wire.BLOCK_ALIGN
        if source_frames:
            self._has_live_audio=True
            self._starved=self._health_starved=False
            self._starved_frames=0
        missing=frames-reserved-source_frames
        if missing:
            if not self._has_live_audio:
                self.startup_silence_frames+=missing
            else:
                self.underrun_frames+=missing
                if not self._starved:self.underruns+=1
                self._starved=True
                if self.driver_flags&4:
                    self.health_underrun_frames+=missing
                    if not self._health_starved:self.health_underruns+=1
                    self._health_starved=True
                else:self._health_starved=False
            # Do not add another startup reserve to one late packet.
            # A sustained interruption still needs a full buffer restart.
            self._starved_frames+=missing
            if self._starved_frames>=self.playback_reserve_frames:
                self._playback_armed=True
        return b'\0'*(reserved*wire.BLOCK_ALIGN)+data+b'\0'*(missing*wire.BLOCK_ALIGN),source_frames

    def health_counters(self):
        with self.lock:
            return dict(underruns=self.health_underruns,dropped=self.health_dropped,
                        underrun_frames=self.health_underrun_frames)

    def _run(self):
        transport=schedule=None
        try:
            identity=self.identity_validator(self.spec,self.descriptor)
            if self._cancelled():raise AudioStreamOpenCancelled('已取消声域独立输出')
            transport=self.transport_factory(identity,descriptor=self.descriptor);self.transport=transport;transport.open()
            schedule=self.scheduling_factory(self.cancel_event,clock=self.clock);self.schedule=schedule;schedule.open()
            self.started.set();deadline=self.clock()
            next_stats=deadline
            period=wire.WIRE_MAX_SUBMIT_FRAMES/wire.SAMPLE_RATE
            while not self._cancelled():
                with self.lock:
                    data,source_frames=self._next_packet()
                if self._cancelled():break
                reply=transport.submit(data)
                with self.lock:
                    self.submitted_bytes+=len(data);self.write_calls+=1;self.accepted_bytes+=reply.accepted_frames*wire.BLOCK_ALIGN
                    self.driver_queued_frames=reply.queued_frames
                    if reply.status==wire.Status.QUEUE_FULL:
                        self.dropped+=1;self.dropped_frames+=len(data)//wire.BLOCK_ALIGN
                        if source_frames and self.driver_flags&4:self.health_dropped+=1
                # SUBMIT verifies owner/generation/sequence/status on every
                # packet. Full counters are diagnostic, not a second per-packet
                # acknowledgement; sample initially and every 100 ms.
                now=self.clock()
                if now>=next_stats:
                    stats=transport.stats()
                    with self.lock:
                        self.stats_queries+=1
                        self.driver_consumed_frames=stats.consumed_frames;self.driver_flags=stats.flags
                        self.driver_dropped_stale_frames=stats.dropped_stale_frames
                        self.driver_late_dpc_count=stats.late_dpc_count
                        self.driver_silence_frames = stats.silence_frames
                        self.driver_rejected_overflow_frames = stats.rejected_overflow_frames
                    next_stats=now+.1
                deadline+=period;remaining=deadline-self.clock()
                if remaining<0:
                    with self.lock:self.late_ticks+=1;self.missed_ticks+=int(-remaining/period)
                    deadline=self.clock();remaining=0
                schedule.wait_until(deadline)
        except BaseException as error:
            self.error=error
        finally:
            self.started.set()
            # Publish cleanup ownership before releasing handles. A caller
            # waking the writer must never cancel a handle already released
            # by this thread. Do not hold the lock during driver close.
            with self.lifecycle_lock:self._resources_closing=True
            if transport:
                try:transport.close()
                except BaseException as error:self.cleanup_error=error
            if schedule:
                try:schedule.close()
                except BaseException as error:self.cleanup_error=error
            with self.lock:self.queue.clear();self.offset=self.queued_bytes=0

    def check_error(self):
        if self.error is not None:raise RuntimeError('声域独立输出已中断：'+str(self.error))
        if self.cleanup_error is not None:raise AudioStreamCleanupError(str(self.cleanup_error))

    def close(self):
        global _cleanup_failed
        self.cancel_event.set()
        with self.lifecycle_lock:
            if not self._resources_closing:
                if self.schedule:self.schedule.cancel()
                if self.transport:
                    try:self.transport.cancel()
                    except Exception as error:self.cleanup_error=error
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(self.close_timeout)
            if self.thread.is_alive():
                _cleanup_failed=True;raise AudioStreamCleanupError('声域独立输出线程尚未退出；不会另开替代通道')
        if self.cleanup_error is not None:
            _cleanup_failed=True;raise AudioStreamCleanupError(str(self.cleanup_error))

    def snapshot(self):
        scheduling=(self.schedule.snapshot() if self.schedule else
            dict(mmcss=False,mmcss_active=False,high_resolution_timer=False,native_wait_active=False,
                 fallback_waits=0,wait_failures=0,errors=[]))
        with self.lock:
            return dict(kind=SINK_KIND,descriptor_id=DESCRIPTOR_ID,protocol_schema=wire.WINDOWS_WIRE_SCHEMA,
                submitted_bytes=self.submitted_bytes,accepted_bytes=self.accepted_bytes,write_calls=self.write_calls,
                queued_ms=self.queued_bytes/wire.BLOCK_ALIGN/wire.SAMPLE_RATE*1000,
                driver_queued_ms=self.driver_queued_frames/wire.SAMPLE_RATE*1000,
                consumed_frames=self.driver_consumed_frames,capture_verified_bytes=None,
                driver_dropped_stale_frames=self.driver_dropped_stale_frames,driver_late_dpc_count=self.driver_late_dpc_count,
                driver_silence_frames=self.driver_silence_frames,
                driver_rejected_overflow_frames=self.driver_rejected_overflow_frames,
                delivery_status='unverified_capture_running' if self.driver_flags&4 else 'unverified_waiting_capture_consumer',
                dropped=self.dropped,dropped_frames=self.dropped_frames,underruns=self.underruns,
                underrun_frames=self.underrun_frames,health_underruns=self.health_underruns,
                health_dropped=self.health_dropped,health_underrun_frames=self.health_underrun_frames,
                startup_silence_ms=self.startup_silence_frames/wire.SAMPLE_RATE*1000,
                reserve_silence_ms=self.reserve_silence_frames/wire.SAMPLE_RATE*1000,
                playback_reserve_ms=self.playback_reserve_frames/wire.SAMPLE_RATE*1000,
                late_ticks=self.late_ticks,missed_ticks=self.missed_ticks,
                mmcss=scheduling['mmcss'],high_resolution_timer=scheduling['high_resolution_timer'],
                scheduling=scheduling,stats_queries=self.stats_queries,stats_interval_ms=100)
