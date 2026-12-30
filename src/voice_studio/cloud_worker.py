"""Thin audio process. Capture/queues/WSS/playback only; never imports RVC/Torch."""
from __future__ import annotations
import json
import os
import queue
import ssl
import sys
import threading
import time
import wave
from pathlib import Path
from .domain import AudioSettings
from .runtime import choose_device, device_key
from .audio_pool import BlockPool
from .audio_streams import open_audio_streams, close_audio_streams, AudioStreamOpenCancelled, AudioStreamCleanupError
from .cloud_security import CloudConnection, CloudAccountClient, CloudNetworkError
from .performance import RollingTimings

output = sys.stdout
write_lock = threading.Lock()


def emit(event, **fields):
    with write_lock:
        output.write(json.dumps(dict(event=event, **fields), ensure_ascii=False, allow_nan=False) + '\n')
        output.flush()


def audio_devices():
    import sounddevice as sd
    apis = sd.query_hostapis()
    devices = []
    for index, raw in enumerate(sd.query_devices()):
        device = dict(raw)
        device.update(index=index, hostapi_name=apis[device['hostapi']]['name'])
        device['key'] = device_key(device)
        device['virtual'] = any(s in device['name'].lower() for s in ('voicemeeter', 'vb-audio', 'cable input', 'cable output'))
        devices.append(device)
    return devices


def parameters(settings):
    return dict(pitch=settings.pitch, formant=settings.formant, index_rate=settings.index_rate,
                rms_mix_rate=settings.rms_mix_rate, threshold=settings.threshold,
                input_noise_reduce=settings.input_denoise, output_noise_reduce=settings.output_denoise)


class ConvertedRecording:
    """Only explicitly requested converted audio; never microphone or network logs."""
    def __init__(self, path):
        if Path(path).suffix.lower() != '.wav':
            raise ValueError('录音保存为 WAV 文件')
        self.queue = queue.Queue(16)
        self.error, self.dropped = None, 0
        self.file = wave.open(str(path), 'wb')
        self.file.setparams((2, 2, 48000, 0, 'NONE', 'not compressed'))
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def _write(self):
        try:
            while (data := self.queue.get()) is not None:
                self.file.writeframesraw(data)
        except Exception:
            self.error = '变声录音写入失败'
        finally:
            self.file.close()

    def feed(self, audio):
        import numpy as np
        try:
            self.queue.put_nowait((np.clip(audio, -1, 1) * 32767).astype('<i2').tobytes())
        except queue.Full:
            self.dropped += 1

    def close(self):
        if self.thread.is_alive():
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                # Stop cannot leave a writer waiting forever behind a full
                # queue. Only explicitly recorded converted audio is dropped.
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    pass
                self.queue.put_nowait(None)
            self.thread.join(timeout=1)


def transient_network_error(error):
    if isinstance(error, ssl.SSLError):
        return False
    if isinstance(error, (CloudNetworkError, TimeoutError, ConnectionError)):
        return True
    from websockets.exceptions import ConnectionClosed
    if isinstance(error, ConnectionClosed):
        code = error.rcvd.code if error.rcvd is not None else 1006
        return code in {1001, 1006, 1012, 1013}
    return False


class CloudAudioSession:
    def __init__(self, raw):
        self.settings = AudioSettings(**raw).validate()
        self.cancel = threading.Event()
        self.commands = queue.Queue()
        self.connection, self.recording = None, None
        self.active = False
        self.thread = threading.Thread(target=self.run, daemon=True)

    def stop(self):
        self.cancel.set()
        connection = self.connection
        if connection and connection.ws:
            # Closing is on a helper thread, not a UI or PortAudio callback.
            threading.Thread(target=connection.ws.close, daemon=True).start()

    def _commands(self):
        while True:
            try:
                request = self.commands.get_nowait()
            except queue.Empty:
                return
            if request['command'] == 'parameters':
                updated = AudioSettings(**request['settings']).validate()
                if any(getattr(updated, key) != getattr(self.settings, key) for key in ('model_id', 'input_key', 'output_key', 'monitor_key', 'block_time')):
                    raise ValueError('切换音色或设备前请先停止变声')
                self.connection.update_parameters(parameters(updated))
                self.settings = updated
            elif request['command'] == 'record':
                if 'recording' not in self.connection.features:
                    raise ValueError('当前服务不包含录音功能')
                if self.recording:
                    self.recording.close()
                    self.recording = None
                else:
                    self.recording = ConvertedRecording(request['path'])
                emit('recording', active=self.recording is not None)

    def run(self):
        uninitialize = None
        try:
            if os.name == 'nt':
                import ctypes
                ole = ctypes.WinDLL('ole32')
                ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                ole.CoInitializeEx.restype = ctypes.c_long
                if ole.CoInitializeEx(None, 0) not in {0, 1}:
                    raise RuntimeError('Windows 音频线程初始化失败，请重新启动客户端')
                uninitialize = ole.CoUninitialize
            for attempt in range(3):
                try:
                    self._run_connected()
                    break
                except Exception as error:
                    if self.cancel.is_set():
                        break
                    if attempt == 2 or not transient_network_error(error):
                        raise
                    emit('state', state='loading')
                    emit('progress', message=f'网络中断，正在重新验证并连接（{attempt+1}/2）')
                    # Old streams, PCM pools and lease were closed first. A new
                    # connection starts at sequence 0 without replaying audio.
                    if self.cancel.wait(.5 * (attempt+1)):
                        break
        except AudioStreamOpenCancelled:
            pass
        except Exception as exc:
            if not self.cancel.is_set():
                message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else '网络或音频会话中断，已停止；可重新开始'
                emit('error', message=message)
        finally:
            self.active = False
            self.cancel.set()
            if uninitialize:
                uninitialize()
            emit('state', state='idle')

    def _run_connected(self):
        import numpy as np
        import sounddevice as sd
        streams = []
        try:
            emit('progress', message='正在验证账号、设备和云端音色…')
            self.connection = CloudConnection()
            ready = self.connection.open(self.settings.model_id, parameters(self.settings))
            if self.cancel.is_set():
                return
            frames = ready['block_frames']
            devices = audio_devices()
            source = choose_device(devices, self.settings.input_key, 'input')
            sink = choose_device(devices, self.settings.output_key, 'output')
            if source['hostapi_name'] != sink['hostapi_name']:
                raise ValueError('输入与输出请使用相同音频接口')
            self.status = 0
            monitor = choose_device(devices, self.settings.monitor_key, 'output') if self.settings.monitor_key else None
            if monitor and (monitor['index'] == sink['index'] or monitor['virtual']):
                raise ValueError('耳返请选择独立的物理耳机')

            def pools():
                self.inputs = BlockPool(frames, 1)
                self.outputs = BlockPool(frames, 2, playback_reserve_frames=1920)
                self.monitor = BlockPool(frames, 2, playback_reserve_frames=1920) if monitor else None
                self.status = 0

            def capture(data, count, times, status):
                self.status += bool(status)
                self.inputs.produce_chunk(data, captured_at=time.perf_counter())

            def playback(data, count, times, status):
                self.status += bool(status)
                self.outputs.render_chunk(data)

            def hear(data, count, times, status):
                self.status += bool(status)
                self.monitor.render_chunk(data)

            def spec(name, kind, device, channels, callback):
                extra = sd.WasapiSettings(auto_convert=True) if device['hostapi_name'] == 'Windows WASAPI' else None
                return dict(name=name, kind=kind, kwargs=dict(device=device['index'], channels=channels,
                    samplerate=48000, blocksize=960, dtype='float32', callback=callback, extra_settings=extra))

            specs = [spec('input', 'InputStream', source, 1, capture), spec('output', 'OutputStream', sink, 2, playback)]
            if monitor:
                specs.append(spec('monitor', 'OutputStream', monitor, 2, hear))
            streams, stream_info = open_audio_streams(sd, specs, self.cancel, before_attempt=pools)
            if self.cancel.is_set():
                return
            self.active = True
            stream_info.update(callback_ms=20, inference_block_ms=frames/48, playback_reserve_ms=40)
            emit('state', state='running', device='加密云端推理', block_ms=frames/48)
            timings, last_health = RollingTimings(), time.monotonic()
            while not self.cancel.is_set():
                if any(not stream.active for stream in streams):
                    raise RuntimeError('音频设备已断开，请重新选择设备')
                self._commands()
                item = self.inputs.take_latest()
                if item is None:
                    self.cancel.wait(.002)
                    continue
                index, data = item
                started = time.perf_counter()
                try:
                    mono = np.ascontiguousarray(np.clip(data[:, 0], -1, 1), dtype='<f4')
                    returned = self.connection.process(mono.tobytes())
                    audio = np.repeat(np.frombuffer(returned, dtype='<f4')[:, None], 2, axis=1)
                    self.outputs.produce(audio)
                    if self.monitor:
                        self.monitor.produce(audio)
                    if self.recording:
                        self.recording.feed(audio)
                    elapsed = (time.perf_counter()-started)*1000
                    timings.append(elapsed)
                    if time.monotonic()-last_health >= .5:
                        queue_at = self.inputs.ready_at[index]
                        emit('health', infer_ms=round(elapsed, 1), block_ms=frames/48,
                            denoise_ms=0, input_denoise=self.settings.input_denoise,
                            output_denoise=self.settings.output_denoise,
                            input_level=float(np.max(np.abs(data))), output_level=float(np.max(np.abs(audio))),
                            underruns=self.outputs.underruns, dropped=self.inputs.dropped+self.outputs.dropped,
                            audio_status=self.status, processing_timings=timings.snapshot(), audio_streams=stream_info,
                            input_queue_wait_ms=(started-queue_at)*1000 if queue_at is not None else None,
                            cloud=True, stage_timings_ms=self.connection.last_telemetry,
                            recording_error=self.recording.error if self.recording else None)
                        last_health = time.monotonic()
                finally:
                    self.inputs.release(index)
        finally:
            self.active = False
            cleanup_error = None
            try:
                close_audio_streams(streams)
            except Exception as error:
                cleanup_error = error
            if self.connection:
                self.connection.close()
                self.connection = None
            if self.recording:
                self.recording.close()
                self.recording = None
                emit('recording', active=False)
            if cleanup_error is not None:
                # Never reopen over a device whose close failed.
                raise AudioStreamCleanupError('音频设备未能完全关闭，请重新检测设备') from cleanup_error


def main():
    global output
    if hasattr(output, 'reconfigure'):
        output.reconfigure(encoding='utf-8', errors='replace')
        sys.stdin.reconfigure(encoding='utf-8', errors='strict')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    sys.stdout = sys.stderr
    session = None
    emit('ready')
    for line in sys.stdin:
        request = {}
        try:
            if len(line) > 20000:
                raise ValueError('请求过大')
            request = json.loads(line)
            command = request['command']
            if command == 'probe':
                config = CloudAccountClient().request('/security/v2/config')
                emit('probe', devices=audio_devices(), accelerators=[], torch='云端', cloud=True,
                     available_model_ids=config.get('available_model_ids', ['free_male', 'free_female']))
            elif command == 'start':
                if session and session.thread.is_alive():
                    raise RuntimeError('请先停止当前变声会话')
                session = CloudAudioSession(request['settings'])
                emit('state', state='loading')
                session.thread.start()
            elif command == 'stop':
                if session:
                    session.stop()
                else:
                    emit('state', state='idle')
            elif command in {'parameters', 'record'}:
                if not session or not session.active:
                    raise RuntimeError('请先开始变声')
                session.commands.put(request)
            elif command == 'exit':
                break
            else:
                raise ValueError('不支持的客户端命令')
        except Exception as exc:
            emit('error', message=str(exc) if isinstance(exc, (RuntimeError, ValueError)) else '云端连接暂不可用')
            if request.get('command') == 'start' and (not session or not session.thread.is_alive()):
                emit('state', state='idle')
    if session:
        session.stop()
        session.thread.join(timeout=3)
