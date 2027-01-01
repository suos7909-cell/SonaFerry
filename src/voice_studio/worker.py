from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
import traceback
import wave
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from .domain import AudioSettings, app_root, content_profile, load_entitlements, read_catalog, require_model, user_root
from .runtime import choose_device
from .performance import PerformanceGuard, calibrated_budget
from .audio_streams import AudioStreamCleanupError, AudioStreamOpenCancelled, close_audio_streams, open_audio_streams
from .stream_recovery import StreamRecovery
from .audio_latency import InputStamp, BlockTiming, PipelineLatency, map_callback_time
from .processed_monitor import ProcessedMonitor, WasapiMonitorBackend, validate_output_key

_output = sys.stdout
_write_lock = threading.Lock()
_cached_kernel = None
from .audio_sinks import audio_sink_capabilities
AUDIO_SINK_CAPABILITIES = audio_sink_capabilities()


def capture_channels(sd, device, extra):
    """Mono first. Some USB/DAW endpoints expose only a stereo format."""
    params = dict(device=device['index'], samplerate=48000, dtype='float32', extra_settings=extra)
    try:
        sd.check_input_settings(channels=1, **params)
        return 1
    except Exception as error:
        if (device.get('hostapi_name') != 'Windows WASAPI' or device.get('max_input_channels', 0) < 2
                or not isinstance(error, getattr(sd, 'PortAudioError', ()))
                or -9998 not in error.args and -9994 not in error.args):
            raise
        sd.check_input_settings(channels=2, **params)
        return 2


def capture_mono(data, channels):
    if channels == 1:
        return data
    # Fixed, phase-stable downmix. A right-only signal must not be discarded.
    return (data[:, :1] + data[:, 1:2]) * 0.5


def emit(event, **data):
    with _write_lock:
        _output.write(json.dumps({"event": event, "emitted_at_unix": time.time(), **data}, ensure_ascii=False) + "\n")
        _output.flush()


def entitlement():
    from .security_mode import protected_local
    if protected_local():
        from .local_runtime import active_entitlements
        return active_entitlements()
    return load_entitlements(user_root() / "license.json", app_root() / "data/license-public-key.txt")


def audio_devices(*, refresh=False):
    # The GUI requires exact endpoint IDs plus physical/virtual driver evidence.
    # Raw PortAudio rows alone cause every third-party route to be filtered out.
    from .audio_inventory import query_audio_devices
    return query_audio_devices(refresh=refresh)


def prepare_engine(asset_root, index_rate=0):
    """Initialize the actual start path; CPU RMVPE needs no ONNX runtime."""
    os.environ['VOICE_STUDIO_ASSETS'] = str(asset_root)
    os.environ['RVC_CUDA_GRAPH'] = '0'
    import torch
    torch.set_num_threads(1)
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:
        pass  # Another voice may have used this worker already.
    from .kernel import RealtimeKernel
    from infer import rmvpe, hubert
    hubert.HUBERT_MODEL_PATH = Path(asset_root) / 'hubert_base'
    hubert.hubert_audio_requires_normalization.cache_clear()
    # DirectML loads its own ONNX dependency lazily inside RMVPE. The CPU
    # compatibility bundle uses .pt weights and must not require that module.
    if index_rate:
        import faiss
    return RealtimeKernel


def inspect_accelerators():
    import torch
    items = []
    try:
        if torch.cuda.is_available():
            for index in range(torch.cuda.device_count()):
                items.append({"backend": "cuda", "index": index, "name": torch.cuda.get_device_name(index), "memory_gb": round(torch.cuda.get_device_properties(index).total_memory / 1024**3, 1), "sm": list(torch.cuda.get_device_capability(index))})
    except Exception as error:
        emit('progress', message='CUDA 设备信息未能完整读取，继续检查其他显卡',
             accelerator_enumeration_error=type(error).__name__)
    try:
        import torch_directml
        for index in range(torch_directml.device_count()):
            items.append({"backend": "directml", "index": index, "name": torch_directml.device_name(index).rstrip("\x00")})
    except Exception:
        # Optional GPU enumeration must not disable microphones or CABLE.
        pass
    return items


def directml_device_order(module, index=-1):
    """Prefer a discrete card over Ryzen's integrated graphics in auto mode."""
    if index>=0:
        return [index]
    import re
    names={n:module.device_name(n).lower() for n in range(module.device_count())}
    def score(n):
        text=names[n]
        if any(x in text for x in ('microsoft basic','software','warp')):return -1
        if re.search(r'\brx\s*\d|\brtx\s*\d|\bgtx\s*\d|radeon pro|\barc\b',text):return 3
        return 1
    return sorted((n for n in names if score(n)>=0),key=score,reverse=True)


def select_backend(choice: str, index: int, rejections=None):
    import torch
    from configs.config import get_device_dtype_sm
    def rejected(backend, device_index, error):
        if rejections is not None:
            rejections.append(dict(backend=backend, index=device_index,
                error_type=type(error).__name__, reason=str(error)[:300]))
    if choice in {"auto", "cuda11", "cuda12", "cuda13"} and torch.cuda.is_available():
        candidates = [index] if index >= 0 else sorted(range(torch.cuda.device_count()), key=lambda n: torch.cuda.get_device_properties(n).total_memory, reverse=True)
        for n in candidates:
            device, dtype, _, _ = get_device_dtype_sm(n)
            if device.type == "cuda":
                try:
                    result = (torch.ones(8, device=device, dtype=dtype) + 1).cpu()
                    if not torch.all(result == 2):
                        raise RuntimeError("CUDA 运算结果不正确")
                    return device, dtype, torch.cuda.get_device_name(n)
                except Exception as error:
                    rejected('cuda', n, error)
                    if choice != "auto":
                        raise
            else:
                rejected('cuda', n, RuntimeError('显存或 CUDA 计算能力未满足当前组件要求'))
        if choice not in {"auto", "directml"}:
            raise RuntimeError("当前 CUDA 组件无法使用所选显卡，请检查驱动、显存和组件版本")
    if choice in {"auto", "directml"}:
        try:
            import torch_directml
            for n in directml_device_order(torch_directml,index):
                try:
                    device = torch_directml.device(n)
                    if (torch.ones(1).to(device) + 1).cpu().item() != 2:
                        raise RuntimeError("DirectML 运算结果不正确")
                    return device, torch.float32, torch_directml.device_name(n).rstrip("\x00")
                except Exception as error:
                    rejected('directml', n, error)
                    if index>=0:raise
            raise RuntimeError('没有可用的 DirectML 显卡')
        except Exception as error:
            rejected('directml', index, error)
            if choice == "directml":
                raise RuntimeError("DirectML 设备不可用，请重新选择显卡或使用 CPU")
    if choice in {"cuda11", "cuda12", "cuda13"}:
        raise RuntimeError("CUDA 不可用，请检查 NVIDIA 驱动和组件")
    return torch.device("cpu"), torch.float32, "CPU"


def cuda_precision_snapshot(torch):
    """Read one supported TF32 API family without mixing old/new controls."""
    matmul, cudnn = torch.backends.cuda.matmul, torch.backends.cudnn
    if hasattr(matmul, 'fp32_precision') and hasattr(cudnn, 'fp32_precision'):
        values = dict(api='fp32_precision', matmul=matmul.fp32_precision,
                      cudnn=cudnn.fp32_precision,
                      cudnn_conv=cudnn.conv.fp32_precision,
                      cudnn_rnn=cudnn.rnn.fp32_precision)
        values['tf32_disabled'] = all(values[key] == 'ieee'
            for key in ('matmul', 'cudnn_conv', 'cudnn_rnn'))
        return values
    return dict(api='allow_tf32', matmul_allow_tf32=matmul.allow_tf32,
                cudnn_allow_tf32=cudnn.allow_tf32,
                tf32_disabled=not matmul.allow_tf32 and not cudnn.allow_tf32)


def configure_inference_precision(torch, device, backend_dtype, precision):
    """Honor CUDA precision before model/cache creation; other backends retain policy."""
    if precision not in {'float32', 'float16'}:
        raise ValueError('推理精度仅支持 float32 或 float16')
    dtype = backend_dtype
    cuda_math = None
    if device.type == 'cuda':
        dtype = (torch.float16 if precision == 'float16' and backend_dtype == torch.float16
                 else torch.float32)
        if dtype == torch.float32:
            matmul, cudnn = torch.backends.cuda.matmul, torch.backends.cudnn
            if hasattr(matmul, 'fp32_precision') and hasattr(cudnn, 'fp32_precision'):
                matmul.fp32_precision = 'ieee'
                cudnn.fp32_precision = 'ieee'
                cudnn.conv.fp32_precision = 'ieee'
                cudnn.rnn.fp32_precision = 'ieee'
            else:
                matmul.allow_tf32 = False
                cudnn.allow_tf32 = False
        cuda_math = cuda_precision_snapshot(torch)
    return dtype, dict(requested=precision, selected_dtype=str(dtype).removeprefix('torch.'),
                       cuda_math_at_initialization=cuda_math)


class RecordingSink:
    def __init__(self, path: Path, sample_rate: int, channels: int):
        if path.suffix.lower() != ".wav":
            raise ValueError("录音保存为 WAV 文件")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.file = wave.open(str(path), "wb")
        self.file.setparams((channels, 2, sample_rate, 0, "NONE", "not compressed"))
        self.queue = queue.Queue(32)
        self.dropped = 0
        self.error = None
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def _write(self):
        try:
            while (data := self.queue.get()) is not None:
                self.file.writeframesraw(data)
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.file.close()

    def feed(self, audio):
        import numpy as np
        if self.error:
            return
        try:
            self.queue.put_nowait((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
        except queue.Full:
            self.dropped += 1

    def close(self):
        while self.thread.is_alive():
            try:
                self.queue.put(None, timeout=0.2)
                break
            except queue.Full:
                continue
        self.thread.join(timeout=10)


def validate_noise_rack(value):
    from .noise_rack import NoiseRackConfig
    from .security_mode import protected_local
    if protected_local() or not ((app_root() / 'data/compat-test.json').is_file()
                                 or (app_root() / 'data/starter-voices.json').is_file()):
        raise ValueError('当前安装版本未包含环境降噪增强组件')
    from dataclasses import asdict
    return asdict(NoiseRackConfig.parse(value))


class Session:
    def __init__(self, parameters, asset_root: str, *, audio_sink=None, noise_rack=None, speaker_focus=False, monitor_only=False):
        if type(speaker_focus) is not bool:
            raise ValueError('声纹参数无效。')
        self.speaker_focus = speaker_focus
        if type(monitor_only) is not bool or (monitor_only and (audio_sink or parameters.get('monitor_key'))):
            raise ValueError('本机耳返只允许一个明确指定的实体播放端。')
        self.monitor_only = monitor_only
        from .driver_feed_protocol import normalize_feed_sink
        self.audio_sink = normalize_feed_sink(audio_sink)
        self.feed_sink = None
        from .security_mode import protected_local
        self.local_guard=None
        if protected_local():
            from .local_runtime import ensure_active
            self.local_guard=ensure_active(parameters['model_id'])
        self.settings = AudioSettings(**parameters).validate(entitlement())
        self.noise_rack_config = validate_noise_rack(noise_rack) if noise_rack is not None else None
        model = next((m for m in read_catalog() if m.id == self.settings.model_id), None)
        if model is None:
            raise ValueError("音色已从目录移除")
        if model.version == 'xvc':
            raise ValueError("参考录音需要使用 X-VC 引擎。")
        require_model(entitlement(), model)
        from .model_store import verify_model
        verify_model(model)
        if self.settings.index_rate and not (model.index and Path(model.index).is_file()):
            raise ValueError("当前音色尚未配置索引，请将音色相似度设为 0")
        self.model = model
        self.asset_root = asset_root
        self.cancel = threading.Event()
        self.commands = queue.Queue()
        self.recording = None
        self.active = False
        self.monitor = None
        self.monitor_intent_key = self.settings.monitor_key or ''
        self.cleanup_ok = True
        self.reusable = True
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        global _cached_kernel
        streams = []
        self.stream_recovery = None
        gpu_sampler = None
        uninitialize = None
        try:
            if os.name == "nt":
                import ctypes
                ole = ctypes.WinDLL("ole32")
                ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                ole.CoInitializeEx.restype = ctypes.c_long
                result = ole.CoInitializeEx(None, 0)
                if result not in {0, 1}:
                    raise RuntimeError("Windows 音频线程初始化失败，请重新启动客户端")
                uninitialize = ole.CoUninitialize
            import numpy as np
            import sounddevice as sd
            import torch
            # Flush subnormal audio floats on this thread to avoid slow CPU DSP
            # after long periods of silence. MXCSR is local to each thread.
            torch.set_flush_denormal(True)
            os.environ["VOICE_STUDIO_ASSETS"] = self.asset_root
            os.environ["RVC_CUDA_GRAPH"] = "0"
            from .kernel import RealtimeKernel
            from .audio_pool import BlockPool
            s = self.settings
            device, dtype, device_name = self._select_and_prepare_backend(np, torch)
            self._begin_live_evidence()
            frames = self.kernel.block_frame
            from .voice_quality import OutputLevelProcessor
            self.output_levels = OutputLevelProcessor(s.output_gain_db)
            emit("performance", message=f"自动测速完成 · 音频块 {frames / 48:g} ms · 上下文 {self.kernel.gui_config.extra_time:g} 秒", block_ms=frames/48)
            if self.cancel.is_set():
                return
            self._open_streams(streams, sd, s, frames, BlockPool)
            self.stream_recovery = StreamRecovery(self.kernel, channels=2)
            if self.cancel.is_set():
                return
            self.active = True
            from .gpu_activity import GpuActivitySampler
            gpu_sampler = GpuActivitySampler(enabled=getattr(self, 'gpu_activity_diagnostics', False), interval=2.0).start()
            self.gpu_activity_sampler = gpu_sampler
            emit("state", state="running", device=device_name, block_ms=frames / 48,
                 speaker_focus=self._focus_snapshot(),
                 inference_execution=self._execution_snapshot(),
                 audio_sink=self.feed_sink.snapshot() if getattr(self, 'feed_sink', None) else None,
                 standard_output_route=getattr(self, 'standard_output_route', None))
            last_health = time.monotonic()
            self.grace_until = last_health + 3
            performance = PerformanceGuard(frames / 48, requested_ms=s.block_time * 1000)
            quiet_since = None
            while not self.cancel.is_set():
                if self.local_guard:self.local_guard.check()
                if getattr(self, 'feed_sink', None):self.feed_sink.check_error()
                self._check_streams(streams)
                self._parameters()
                self._drain_latency_events()
                block = self.inputs.take_latest()
                if block is None:
                    self.cancel.wait(0.002)
                    continue
                index, data = block
                next_budget = None
                start = time.perf_counter()
                captured_at = self.inputs.captured_at[index]
                ready_at = self.inputs.ready_at[index]
                queue_wait_ms = max(0, (start - ready_at) * 1000) if ready_at is not None else None
                input_block_age_ms = max(0, (start - captured_at) * 1000) if captured_at is not None else None
                try:
                    audio = self.stream_recovery.process(data,
                        sample_position=self.inputs.sample_positions[index])
                    rack = getattr(self.kernel, 'noise_rack', None)
                    if rack is not None and rack.calibration_result is not None:
                        from dataclasses import asdict
                        self.noise_rack_config = asdict(rack.config)
                        self.kernel.gui_config.noise_rack = self.noise_rack_config
                        emit('noise_calibration', **rack.calibration_result)
                        rack.calibration_result = None
                    if not np.isfinite(audio).all():
                        raise RuntimeError("音色输出包含无效数值")
                    audio = self.output_levels.process(audio, input_audio=data)
                    completed_at = time.perf_counter()
                    timing = BlockTiming(InputStamp(
                        sample_position=self.inputs.sample_positions[index],
                        captured_at=captured_at, ready_at=ready_at,
                        adc_at=self.inputs.adc_at[index]),
                        processing_started_at=start, processing_finished_at=completed_at,
                        enqueued_at=time.perf_counter(),
                        generation=self.stream_info.get('generation', 0))
                    self.pipeline_latency.record(timing)
                    self.pipeline_latency.observe_processing(getattr(self.kernel, 'timings_ms', {}),
                        getattr(getattr(self.kernel, 'rvc', None), 'timings_ms', {}))
                    if getattr(self, 'feed_sink', None):
                        # A successful Feed write has no PortAudio DAC receipt.
                        self.outputs.produce(audio)
                    else:
                        self.outputs.produce(audio, timing=timing)
                    if self.monitor is not None and self.monitor.enabled:
                        self.monitor_latency.record(timing)
                        self.monitor.produce(audio, timing=timing)
                    if self.recording:
                        self.recording.feed(audio)
                    elapsed = (time.perf_counter() - start) * 1000
                    now = time.monotonic()
                    quiet = float(np.mean(data * data)) < 10 ** (-45 / 10) and (
                        not self.settings.input_denoise or self.kernel.input_denoiser.speech_probability < .3)
                    quiet_since = (quiet_since if quiet_since is not None else now) if quiet else None
                    if now >= self.grace_until:
                        next_budget = performance.observe(elapsed, now=now,
                            **self._audio_health_counters(),
                            recovery_allowed=quiet_since is not None and now - quiet_since >= .6)
                    if time.monotonic() - last_health >= 0.5:
                        current = entitlement()
                        require_model(current, self.model)
                        self.settings.validate(current)
                        if self.recording and not current.feature("recording"):
                            self._stop_recording()
                        monitor_status = self._monitor_snapshot()
                        use_rnnoise = self.settings.input_denoise and not self.speaker_focus
                        emit("health", denoise_ms=round(self.kernel.denoise_ms, 1), block_ms=frames / 48, input_denoise=use_rnnoise, output_denoise=self.settings.output_denoise, speech_probability=round(self.kernel.input_denoiser.speech_probability, 3) if use_rnnoise else 0., infer_ms=round(elapsed, 1), input_level=float(np.max(np.abs(data))), output_level=float(np.max(np.abs(audio))), underruns=max(0, self.outputs.underruns-getattr(self.outputs, 'startup_underruns', 0)), dropped=self.inputs.dropped + self.outputs.dropped, audio_status=self.callback_status, recording_dropped=self.recording.dropped if self.recording else 0, recording_error=self.recording.error if self.recording else None,
                            processing_timings=performance.timings.snapshot(),
                            speaker_focus=self._focus_snapshot(),
                            model_context=self._context_snapshot(),
                            pipeline_latency=self._latency_snapshot(),
                            f0_calibration=getattr(self, 'f0_calibration', {}),
                            f0_analysis=getattr(getattr(self.kernel, 'rvc', None), 'f0_analysis', {}),
                            output_levels=self.output_levels.snapshot(reset_window=True),
                            stream_recovery=self.stream_recovery.snapshot(),
                            rvc_stage_host_ms=getattr(getattr(self.kernel, 'rvc', None), 'timings_ms', {}),
                            sola_similarity=getattr(self.kernel, 'sola_similarity', None),
                            stage_timings_ms={key: round(value, 3) for key, value in self.kernel.timings_ms.items()},
                            inference_execution=self._execution_snapshot(),
                            input_queue_wait_ms=queue_wait_ms, input_block_age_ms=input_block_age_ms, audio_streams=self.stream_info,
                            monitor_underruns=monitor_status.get('playback_underruns', monitor_status.get('underruns', 0)),
                            monitor_dropped=monitor_status.get('dropped_blocks', 0),
                            monitor_audio_status=monitor_status.get('callback_status', 0),
                            monitor=monitor_status,
                            input_rack=rack.snapshot() if rack is not None else None,
                            audio_sink=self.feed_sink.snapshot() if getattr(self, 'feed_sink', None) else None)
                        last_health = time.monotonic()
                finally:
                    self.inputs.release(index)
                if next_budget is not None and not self.cancel.is_set():
                    adjustment_started = time.perf_counter()
                    message = "负载已稳定，正在降低音频缓冲" if performance.last_reason == "recovered" else "检测到持续负载升高，正在自动调整音频缓冲"
                    emit("performance", message=f"{message}至 {next_budget:g} ms", block_ms=next_budget, reason=performance.last_reason)
                    self._close_monitor()
                    close_audio_streams(streams)
                    streams.clear()
                    self.kernel.gui_config.block_time = next_budget / 1000
                    self.kernel.setup()
                    self._warm_kernel(np)
                    self._begin_live_evidence()
                    self.output_levels.reset()
                    if self.cancel.is_set():
                        return
                    frames = self.kernel.block_frame
                    self._open_streams(streams, sd, self.settings, frames, BlockPool)
                    self.stream_recovery = StreamRecovery(self.kernel, channels=2)
                    performance.reconfigure(frames / 48, now=time.monotonic())
                    quiet_since = None
                    self.grace_until = time.monotonic() + 3
                    emit("performance", message=f"变声已恢复 · 自动稳定缓冲 {frames / 48:g} ms", block_ms=frames/48,
                        reconfigure_pause_ms=(time.perf_counter()-adjustment_started)*1000,
                        adjustment_completed=True)
        except AudioStreamOpenCancelled:
            pass
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            details = {'stream_recovery': self.stream_recovery.snapshot()} if self.stream_recovery else {}
            emit("error", message=str(exc), **details)
        finally:
            if gpu_sampler is not None:
                gpu_sampler.stop()
            self.active = False
            self.cancel.set()
            cleanup_ok = self._close_monitor()
            try:
                close_audio_streams(streams)
            except AudioStreamCleanupError as exc:
                cleanup_ok = False
                emit("error", message=str(exc))
            self.cleanup_ok = self.reusable = bool(cleanup_ok)
            # An idle, cached voice model must never retain a speaker profile.
            if getattr(getattr(self, 'kernel', None), 'speaker_focus', None) is not None:
                self.kernel.speaker_focus = None
                self.kernel.focus_mask = None
            self._stop_recording()
            if uninitialize:
                uninitialize()
            emit("state", state="idle", cleanup_ok=self.cleanup_ok)

    def _focus_snapshot(self):
        focus = getattr(getattr(self, 'kernel', None), 'speaker_focus', None)
        return focus.snapshot() if focus is not None else {'enabled': False}

    def _select_and_prepare_backend(self, np, torch):
        global _cached_kernel
        s = self.settings
        self.backend_fallback_reason = None
        self.backend_attempts = []
        self.backend_rejections = []
        choices = [(s.component, s.device_index)]
        tried = set()
        enumeration_done = False
        while choices:
            if getattr(self, 'cancel', None) is not None and self.cancel.is_set():
                raise AudioStreamOpenCancelled('启动已取消')
            choice, index = choices.pop(0)
            started = time.perf_counter()
            attempt = dict(component=choice, requested_index=index, status='selecting')
            device = None
            try:
                device, dtype, device_name = select_backend(choice, index, self.backend_rejections)
                dtype, self.precision_policy = configure_inference_precision(
                    torch, device, dtype, getattr(s, 'inference_precision', 'float32'))
                identity = (device.type, getattr(device, 'index', None) or 0)
                if identity in tried:
                    continue
                tried.add(identity)
                attempt.update(device=str(device), device_name=device_name, status='warming')
                self._prepare_backend(np, torch, device, dtype, device_name)
                if getattr(self, 'cancel', None) is not None and self.cancel.is_set():
                    raise AudioStreamOpenCancelled('启动已取消')
                attempt.update(status='ready', elapsed_ms=round((time.perf_counter()-started)*1000, 2))
                self.backend_attempts.append(attempt)
                if s.component == 'auto' and device.type == 'cpu' and not self.backend_fallback_reason:
                    self.backend_fallback_reason = ('自动选择未找到通过检查的显卡后端；详见拒绝记录'
                        if self.backend_rejections else '自动选择未找到可运行的显卡后端')
                self.actual_device, self.actual_device_name = device, device_name
                return device, dtype, device_name
            except AudioStreamOpenCancelled:
                raise
            except Exception as error:
                attempt.update(status='failed', error_type=type(error).__name__,
                    reason=str(error)[:300], elapsed_ms=round((time.perf_counter()-started)*1000, 2))
                self.backend_attempts.append(attempt)
                if s.component != 'auto' or choice == 'cpu':
                    raise
                self.backend_fallback_reason = '；'.join(
                    f"{a.get('device_name', a['component'])}：{a['error_type']}" for a in self.backend_attempts
                    if a['status'] == 'failed')
                # Release a partially loaded core before warming another GPU.
                _cached_kernel = None
                failed = getattr(self, 'kernel', None)
                for name in ('input_denoiser', 'output_denoiser'):
                    denoiser = getattr(failed, name, None)
                    if denoiser is not None:
                        denoiser.close()
                self.kernel = None
                del failed
                traceback.clear_frames(error.__traceback__)
                error.__traceback__ = None
                import gc
                gc.collect()
                if getattr(device, 'type', None) == 'cuda':
                    empty_cache = getattr(getattr(torch, 'cuda', None), 'empty_cache', None)
                    if callable(empty_cache):
                        try:
                            empty_cache()
                        except RuntimeError:
                            pass  # A failed CUDA context must not prevent CPU fallback.
                if not enumeration_done:
                    enumeration_done = True
                    try:
                        accelerators = inspect_accelerators()
                    except Exception as enumeration_error:
                        accelerators = []
                        emit('progress', message='其他显卡枚举未完成，将保留 CPU 回退',
                             enumeration_error=type(enumeration_error).__name__)
                    for row in accelerators:
                        family = row.get('backend')
                        n = row.get('index')
                        kind = 'cuda' if family == 'cuda' else 'privateuseone'
                        if (family in {'cuda', 'directml'} and type(n) is int and n >= 0
                                and (s.device_index < 0 or n == s.device_index)
                                and (kind, n) not in tried):
                            runtime_id = getattr(self, 'runtime_component_id', None)
                            cuda_choice = runtime_id if runtime_id in {'cuda11', 'cuda12', 'cuda13'} else 'cuda12'
                            choices.append((cuda_choice if family == 'cuda' else 'directml', n))
                    choices.append(('cpu', -1))
                emit('progress', message='当前显卡预热未完成，正在尝试其他可用推理设备',
                     backend_attempts=list(self.backend_attempts))
        raise RuntimeError('没有通过完整模型预热的推理设备')

    def _begin_live_evidence(self):
        evidence = getattr(self.kernel, 'execution_evidence', None)
        if evidence is not None:
            evidence.begin_live()

    def _execution_snapshot(self):
        evidence = getattr(self.kernel, 'execution_evidence', None)
        if evidence is None:
            return None
        snapshot = evidence.snapshot()
        snapshot.update(requested_component=self.settings.component,
                        precision_policy=getattr(self, 'precision_policy', None),
                        runtime_component=getattr(self, 'runtime_component_id', None),
                        device_name=getattr(self, 'actual_device_name', 'unknown'),
                        fallback_reason=getattr(self, 'backend_fallback_reason', None),
                        backend_attempts=getattr(self, 'backend_attempts', []),
                        backend_preflight_rejections=getattr(self, 'backend_rejections', []))
        sampler = getattr(self, 'gpu_activity_sampler', None)
        if sampler is not None:
            snapshot['gpu_activity'] = sampler.snapshot()
            snapshot['driver_gpu_activity_verified'] = (snapshot['gpu_activity']['activity_observed']
                if snapshot['gpu_activity']['status'] in {'sampled', 'partial'} else None)
        return snapshot

    def _prepare_backend(self, np, torch, device, dtype, device_name):
        global _cached_kernel
        from .kernel import RealtimeKernel
        cpu_pitch = (app_root()/'data/compat-test.json').is_file()
        cpu_work = device.type == 'cpu' or (device.type == 'privateuseone' and cpu_pitch)
        from .quality_settings import cpu_threads
        context = self.settings.extra_time if device.type == 'cpu' else 1.5
        torch.set_num_threads(cpu_threads(os.cpu_count(), context) if cpu_work else 1)
        emit("progress", message=f"正在加载音色 · {device_name}")
        cache_key = (str(device), dtype, self.asset_root)
        self.kernel = _cached_kernel[1] if _cached_kernel and _cached_kernel[0] == cache_key else RealtimeKernel()
        self.kernel.speaker_focus = None
        if getattr(self, 'speaker_focus', False):
            from .speaker_focus import open_focus
            emit('progress', message='正在本机校验声纹并准备说话人分离')
            self.kernel.speaker_focus = open_focus(True, device if device.type == 'cuda' else 'cpu')
        s = self.settings
        self.kernel.config = SimpleNamespace(device=device, is_half=dtype == torch.float16,
            directml_cpu_pitch=cpu_pitch, pitch_protection=s.pitch_protection)
        # This is retained past audio, not extra microphone lookahead: the
        # kernel advances skip_head by the same amount. Honor the configured
        # context on every backend and measure its cost in the full warmup.
        context = s.extra_time
        self.kernel.gui_config = SimpleNamespace(pth_path=self.model.weights, index_path=self.model.index or "", pitch=s.pitch, formant=s.formant, index_rate=s.index_rate, rms_mix_rate=s.rms_mix_rate, block_time=s.block_time, crossfade_time=s.crossfade_time, extra_time=context, threhold=s.threshold, I_noise_reduce=s.input_denoise, O_noise_reduce=s.output_denoise, denoise_strength=getattr(s, 'denoise_strength', .75), f0method=s.f0method, sr_type="sr_device")
        self.kernel.gui_config.noise_rack = (getattr(self, 'noise_rack_config', None)
            if self.kernel.speaker_focus is None else None)
        self.kernel.gui_config.hum_filter = getattr(s, 'hum_filter', 'auto')
        self.kernel.gui_config.quality_alignment = True
        # The model has already passed verify_model. Match the weights,
        # not a display name or a user-editable preset. Reset on every swap.
        self.kernel.gui_config.content_profile = content_profile(getattr(self.model, 'sha256', None))
        self.kernel.gui_config.tail_protection = s.tail_protection
        self.kernel.function = "vc"
        self.kernel.get_device_samplerate = lambda: 48000
        self.kernel.get_device_channels = lambda: 2
        self.kernel.setup()
        if (self.kernel.gui_config.noise_rack or {}).get('mode') in ('jing', 'gtcrn'):
            emit('progress', message='正在准备输入降噪机架')
            self.kernel.noise_rack.warmup()
        _cached_kernel = (cache_key, self.kernel)
        timings = self._warm_kernel(np)
        from .f0_calibration import calibrate_f0_threads, forget_calibration
        baseline_threads = torch.get_num_threads() if hasattr(torch, 'get_num_threads') else None
        self.f0_calibration = calibrate_f0_threads(self.kernel, np, torch,
            cancelled=self.cancel.is_set)
        if self.f0_calibration['status'] in ('calibrated_pending_normal_warmup', 'cached_pending_normal_warmup'):
            try:
                timings = self._warm_kernel(np)
                if self.cancel.is_set():
                    raise AudioStreamOpenCancelled('启动已取消')
                self.f0_calibration['status'] = ('cached' if self.f0_calibration['status'].startswith('cached')
                    else 'calibrated')
                self.f0_calibration['full_warmup_passed'] = True
            except AudioStreamOpenCancelled:
                raise
            except Exception as error:
                forget_calibration(self.f0_calibration)
                if baseline_threads is not None:
                    torch.set_num_threads(baseline_threads)
                self.f0_calibration.update(status='baseline_retained', selected_threads=baseline_threads,
                    full_warmup_passed=False, reason='selected_full_warmup_failed: '+type(error).__name__)
                self.kernel.reset_stream()
                timings = self._warm_kernel(np)
        if self.f0_calibration['status'] != 'skipped':
            emit('performance', message='音高线程校准完成；保持原音高模型及音频线路',
                f0_calibration=self.f0_calibration)
        target_ms = calibrated_budget(s.block_time * 1000, timings)
        if target_ms > self.kernel.block_frame / 48:
            self.kernel.gui_config.block_time = target_ms / 1000
            self.kernel.setup()
            timings = self._warm_kernel(np)
        self.f0_calibration.update(final_block_ms=self.kernel.block_frame/48,
            actual_context_seconds=self.kernel.gui_config.extra_time,
            final_completed_warmup_ms=timings)

    def _warm_kernel(self, np):
        frames = self.kernel.block_frame
        phase = np.arange(frames, dtype=np.float32)
        warm = (0.02 * np.sin(2 * np.pi * 220 * phase / 48000)).reshape(-1, 1)
        timings = []
        emit("progress", message="正在预热音色并自动测试推理速度")
        for index in range(8):
            if self.cancel.is_set():
                return timings
            started = time.perf_counter()
            audio = self.kernel.process(warm)
            if audio.shape != (frames, 2) or not np.isfinite(audio).all():
                raise RuntimeError("预热输出无效，已停止启动")
            if index >= 2:
                timings.append((time.perf_counter()-started)*1000)
        self.kernel.reset_stream()
        self.kernel.process(np.zeros((frames, 1), dtype=np.float32))
        # A silent prime must not become the live noise profile.
        self.kernel.reset_stream()
        return timings

    def _context_snapshot(self):
        kernel = getattr(self, 'kernel', None)
        past = getattr(kernel, 'extra_frame', None)
        block = getattr(kernel, 'block_frame', None)
        audio = getattr(kernel, 'input_wav', None)
        window = len(audio) if audio is not None else None
        return dict(requested_past_seconds=self.settings.extra_time,
                    actual_past_seconds=past/48000 if past is not None else None,
                    analysis_window_ms=window/48 if window is not None else None,
                    processing_block_ms=block/48 if block is not None else None,
                    trailing_context_ms=(window-past-block)/48
                    if None not in (window, past, block) else None,
                    physical_latency_measured=False)

    def _audio_health_counters(self):
        # Optional headphone monitoring does not carry the game/OBS signal.
        # Its jitter is reported separately and must not stop that main route.
        if getattr(self, 'feed_sink', None) and hasattr(self.feed_sink, 'health_counters'):
            output = self.feed_sink.health_counters()
        else:
            output = dict(underruns=self.outputs.underruns, dropped=self.outputs.dropped)
        return dict(underruns=output['underruns'],
                    dropped=self.inputs.dropped + output['dropped'],
                    callback_errors=self.callback_status)

    def _check_streams(self, streams):
        # Optional monitor streams have a separate lifecycle owner and never
        # participate in the main input/output route's disconnection check.
        if any(not stream.active for stream in streams):
            # Feed.active follows this same cancellation event. Stop can
            # arrive after the loop test, during the stream status query.
            if self.cancel.is_set():
                raise AudioStreamOpenCancelled('已停止变声')
            raise RuntimeError("音频设备已断开，请重新选择设备")

    def _monitor_snapshot(self):
        monitor = getattr(self, 'monitor', None)
        if monitor is not None:
            return monitor.snapshot()
        return getattr(self, '_last_monitor_snapshot', dict(state='disabled', enabled=False,
            underruns=0, dropped_blocks=0, callback_status=0, cleanup_complete=True))

    def _close_monitor(self):
        monitor = getattr(self, 'monitor', None)
        if monitor is None:
            return True
        try:
            status = monitor.stop()
            self._last_monitor_snapshot = status
            if not status['cleanup_complete']:
                raise RuntimeError('无法确认耳返设备已关闭，暂不打开替代设备')
        except Exception as exc:
            emit('monitor', state='failed', output_key=getattr(self, 'monitor_intent_key', ''),
                message=str(exc))
            return False
        self.monitor = None
        return True

    def _start_monitor(self, sd, frames, output_device=None):
        # Intent is independent of saved preferences: dynamic off must survive
        # PerformanceGuard's later kernel/frame-size reconfiguration.
        if not hasattr(self, 'monitor_intent_key'):
            self.monitor_intent_key = self.settings.monitor_key or ''
        if not self._close_monitor():
            return
        self._monitor_sd, self._monitor_frames = sd, frames
        self._monitor_output_device = output_device
        self.monitor_latency = PipelineLatency()
        try:
            backend = WasapiMonitorBackend(sd, audio_devices, excluded_device=output_device)
            self.monitor = ProcessedMonitor(backend, frames, self.cancel, emit)
            self.monitor.start()
            self.monitor.request(self.monitor_intent_key)
        except Exception as exc:
            emit('monitor', state='failed', output_key=self.monitor_intent_key, message=str(exc))

    def _drain_latency_events(self):
        tracker = getattr(self, 'pipeline_latency', None)
        output = getattr(self, 'outputs', None)
        if tracker is not None and hasattr(output, 'drain_playback_events'):
            for event in output.drain_playback_events():
                tracker.observe_playback(event)
        monitor = getattr(self, 'monitor', None)
        if monitor is not None and hasattr(monitor, 'drain_playback_events'):
            # Monitor scheduling must never stand in for the main CABLE route.
            for event in monitor.drain_playback_events():
                self.monitor_latency.observe_playback(event)

    def _latency_snapshot(self):
        self._drain_latency_events()
        tracker = getattr(self, 'pipeline_latency', None)
        if tracker is None:
            return {}
        snapshot = tracker.snapshot()
        snapshot.update(endpoint=('feed_submission_only' if getattr(self, 'feed_sink', None)
            else 'portaudio_playback_endpoint'),
            external_capture_verified=False,
            telemetry_events_dropped=getattr(self.outputs, 'playback_events_dropped', 0),
            alignment=dict(sola_offset_ms=getattr(self.kernel, 'sola_offset_samples', 0)/48,
                model_tail_context_ms=(getattr(self.kernel, 'crossfade_frame', 0)
                    +getattr(self.kernel, 'sola_search_frame', 0))/48,
                output_lookahead_ms=self.stream_info.get('output_lookahead_ms'),
                speaker_focus_buffer_ms=self._focus_snapshot().get('buffer_ms', 0.),
                note='Block scheduling estimate excludes verified speech-content alignment and external app buffering'))
        if self.monitor is not None and self.monitor.enabled:
            snapshot['monitor'] = self.monitor_latency.snapshot()
        return snapshot

    def _open_streams(self, streams, sd, s, frames, BlockPool):
        if getattr(self, 'audio_sink', None) is not None:
            return self._open_feed_streams(streams, sd, s, frames, BlockPool)
        self.feed_sink = None
        devices = audio_devices()
        input_device = choose_device(devices, s.input_key, "input")
        output_device = choose_device(devices, s.output_key, "output")
        if input_device["hostapi_name"] != output_device["hostapi_name"]:
            raise ValueError("输入与输出请使用相同音频接口")
        self.standard_output_route = None
        if getattr(self, 'monitor_only', False):
            from .audio_inventory import is_physical_microphone
            from .xvc_output import validate_monitor_device
            if not is_physical_microphone(input_device):
                raise ValueError('本机耳返需要有效的 WASAPI 实体麦克风。')
            validate_monitor_device(output_device)
        if output_device.get('family') in ('vbcable', 'voicemeeter'):
            from .audio_inventory import require_virtual_output_pair
            self.standard_output_route = require_virtual_output_pair(output_device)
        extra = sd.WasapiSettings(auto_convert=True) if input_device["hostapi_name"] == "Windows WASAPI" else None
        channels = capture_channels(sd, input_device, extra)
        sd.check_output_settings(device=output_device["index"], channels=2, samplerate=48000, dtype="float32", extra_settings=extra)
        def prepare_attempt():
            # All streams from a failed attempt are closed before this hook.
            from .audio_pool import rvc_playback_reserve
            reserve = rvc_playback_reserve(frames)
            self.inputs = BlockPool(frames, 1)
            self.outputs = BlockPool(frames, 2, playback_reserve_frames=reserve, fade_frames=240)
            self.callback_status = 0
            self.pipeline_latency = PipelineLatency()

        prepare_attempt()

        def input_callback(data, count, times, status):
            host_now = time.perf_counter()
            if status:
                self.callback_status += 1
                self.inputs.mark_input_gap()
            self.inputs.produce_chunk(capture_mono(data, channels), captured_at=host_now,
                adc_at=map_callback_time(times, 'inputBufferAdcTime', host_now))

        def output_callback(data, count, times, status):
            host_now = time.perf_counter()
            if status:
                self.callback_status += 1
            self.outputs.render_chunk(data, rendered_at=host_now,
                dac_at=map_callback_time(times, 'outputBufferDacTime', host_now))

        specs = [
            {"name": "input", "kind": "InputStream", "kwargs": dict(device=input_device["index"], channels=channels, samplerate=48000, blocksize=frames, dtype="float32", callback=input_callback, extra_settings=extra)},
            {"name": "output", "kind": "OutputStream", "kwargs": dict(device=output_device["index"], channels=2, samplerate=48000, blocksize=frames, dtype="float32", callback=output_callback, extra_settings=extra)},
        ]
        # Keep the model's stable inference block, but avoid imposing that same
        # large block on WASAPI's device buffers. Other hosts retain their old
        # block size; an unsupported small callback safely falls back as a group.
        callback_frames = min(frames, 960) if input_device["hostapi_name"] == "Windows WASAPI" else frames
        sizes = list(dict.fromkeys((callback_frames, frames)))
        for callback_frames in sizes:
            for spec in specs:
                spec["kwargs"]["blocksize"] = callback_frames
            try:
                opened, self.stream_info = open_audio_streams(sd, specs, self.cancel, before_attempt=prepare_attempt)
                break
            except (AudioStreamOpenCancelled, AudioStreamCleanupError):
                raise
            except Exception:
                if callback_frames == frames:
                    raise
        self.stream_info.update(callback_ms=callback_frames / 48,
            inference_block_ms=frames / 48, blocksize_fallback=callback_frames == frames and sizes[0] != frames,
            playback_reserve_ms=self.outputs.playback_reserve_frames/48, playback_edge_fade_ms=5,
            output_lookahead_ms=5)
        self.stream_info["generation"] = getattr(self, "stream_generation", 0) + 1
        self.stream_generation = self.stream_info["generation"]
        streams.extend(opened)
        if not getattr(self, 'monitor_only', False):
            self._start_monitor(sd, frames, output_device)
        emit("performance", message=f"音频设备收发块 {callback_frames / 48:g} ms · 推理块 {frames / 48:g} ms" + (" · 已回退兼容缓冲" if self.stream_info["fallback_used"] or self.stream_info["blocksize_fallback"] else ""), audio_streams=self.stream_info)

    def _open_feed_streams(self, streams, sd, s, frames, BlockPool):
        from .audio_sinks import create_audio_sink
        devices = audio_devices()
        input_device = choose_device(devices, s.input_key, 'input')
        from .audio_inventory import manual_capture_kind
        if (input_device.get('endpoint_id') == self.audio_sink['capture_endpoint_id']
                or (input_device.get('classification') != 'physical' and not manual_capture_kind(input_device))):
            raise ValueError('独立声卡变声输入请选择已核验的实体麦克风，请重新检测并选择')
        extra = sd.WasapiSettings(auto_convert=True) if input_device['hostapi_name'] == 'Windows WASAPI' else None
        channels = capture_channels(sd, input_device, extra)
        def prepare_attempt():
            self.inputs = BlockPool(frames, 1)
            self.callback_status = 0
            self.pipeline_latency = PipelineLatency()
        prepare_attempt()
        def input_callback(data, count, times, status):
            host_now = time.perf_counter()
            if status:
                self.callback_status += 1
                self.inputs.mark_input_gap()
            self.inputs.produce_chunk(capture_mono(data, channels), captured_at=host_now,
                adc_at=map_callback_time(times, 'inputBufferAdcTime', host_now))
        specs = [dict(name='input', kind='InputStream', kwargs=dict(device=input_device['index'],
            channels=channels, samplerate=48000, blocksize=frames, dtype='float32',
            callback=input_callback, extra_settings=extra))]
        callback_frames = min(frames, 960) if input_device['hostapi_name'] == 'Windows WASAPI' else frames
        sizes = list(dict.fromkeys((callback_frames, frames)))
        for callback_frames in sizes:
            for spec in specs:spec['kwargs']['blocksize'] = callback_frames
            try:
                opened, self.stream_info = open_audio_streams(sd, specs, self.cancel, before_attempt=prepare_attempt)
                break
            except (AudioStreamOpenCancelled, AudioStreamCleanupError):
                raise
            except Exception:
                if callback_frames == frames:raise
        sink = None
        try:
            from .audio_pool import rvc_playback_reserve
            from .voxmod_audio_descriptor import SINK_KIND
            reserve = ({'playback_reserve_frames': rvc_playback_reserve(frames)}
                       if self.audio_sink.get('kind') == SINK_KIND else {})
            sink = create_audio_sink(self.audio_sink, block_frames=frames, cancellation=self.cancel, **reserve)
            self.feed_sink = self.outputs = sink
            sink.start()
        except Exception:
            close_audio_streams([*opened, *([sink] if sink else [])])
            raise
        streams.extend([*opened, sink])
        self._start_monitor(sd, frames)
        self.stream_info.update(callback_ms=callback_frames/48, inference_block_ms=frames/48,
            blocksize_fallback=callback_frames == frames and sizes[0] != frames,
            audio_sink=sink.snapshot(), output_lookahead_ms=5)
        self.stream_generation = getattr(self, 'stream_generation', 0) + 1
        self.stream_info['generation'] = self.stream_generation
        emit('performance', message='独立声卡写通道已打开；请在游戏/OBS选择虚拟麦并确认收到变声，写入成功不代表已送达',
             audio_streams=self.stream_info)

    def _parameters(self):
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                if command["command"] == "parameters":
                    if 'audio_sink' in command and command['audio_sink'] != getattr(self, 'audio_sink', None):
                        raise ValueError('更换音频输出线路需要先停止变声')
                    updated = AudioSettings(**command["settings"]).validate(entitlement())
                    restart = ("model_id", "component", "device_index", "input_key", "output_key", "monitor_key", "block_time", "crossfade_time", "extra_time", "f0method", "pitch_protection", "tail_protection", "inference_precision", "hum_filter")
                    if any(getattr(updated, n) != getattr(self.settings, n) for n in restart):
                        raise ValueError("这些设置需要停止变声后调整")
                    if updated.index_rate and not (self.model.index and Path(self.model.index).is_file()):
                        raise ValueError("当前音色尚未配置索引，请将音色相似度设为 0")
                    self.kernel.rvc.change_index_rate(updated.index_rate)
                    self.kernel.rvc.change_key(updated.pitch)
                    self.kernel.rvc.change_formant(updated.formant)
                    if (updated.input_denoise and not self.settings.input_denoise) or (updated.output_denoise and not self.settings.output_denoise):
                        self.grace_until = time.monotonic() + 3
                    rack = getattr(self.kernel, 'noise_rack', None)
                    if rack is not None and (updated.denoise_strength != self.settings.denoise_strength
                            or updated.input_denoise != self.settings.input_denoise):
                        from dataclasses import asdict
                        rack.invalidate_profile()
                        self.noise_rack_config = asdict(rack.config)
                        self.kernel.gui_config.noise_rack = self.noise_rack_config
                        emit('noise_profile_invalidated', message='麦克风降噪设置已变化，请重新测量底噪。')
                    self.settings = updated
                    if getattr(self, 'output_levels', None) is not None:
                        self.output_levels.set_gain_db(updated.output_gain_db)
                    for target, source in {"pitch": "pitch", "formant": "formant", "index_rate": "index_rate", "rms_mix_rate": "rms_mix_rate", "threhold": "threshold", "I_noise_reduce": "input_denoise", "O_noise_reduce": "output_denoise", "denoise_strength": "denoise_strength"}.items():
                        setattr(self.kernel.gui_config, target, getattr(updated, source))
                elif command['command'] == 'speaker_mode':
                    focus = getattr(self.kernel, 'speaker_focus', None)
                    if focus is None:
                        raise ValueError('请先开启“只听我说”。')
                    focus.set_mode(command['mode'])
                elif command['command'] == 'noise_rack':
                    if getattr(self, 'speaker_focus', False):
                        raise ValueError('“只听我说”已接管输入降噪。')
                    config = validate_noise_rack(command['config'])
                    if config['mode'] != self.kernel.noise_rack.config.mode:
                        raise ValueError('切换降噪方案需要先停止变声')
                    self.noise_rack_config = config
                    self.kernel.gui_config.noise_rack = config
                    self.kernel.noise_rack.configure(config)
                    self.kernel.input_gate.reset()
                elif command['command'] == 'monitor':
                    key = validate_output_key(command.get('output_key'))
                    self.monitor_intent_key = key
                    if self.monitor is None:
                        self._start_monitor(self._monitor_sd, self._monitor_frames,
                            getattr(self, '_monitor_output_device', None))
                    else:
                        self.monitor.request(key)
                elif command['command'] == 'noise_calibrate':
                    if getattr(self, 'speaker_focus', False):
                        raise ValueError('“只听我说”已接管输入降噪。')
                    validate_noise_rack(self.noise_rack_config)
                    if not self.settings.input_denoise:
                        raise ValueError('请先开启麦克风降噪')
                    self.kernel.noise_rack.begin_calibration()
                elif command["command"] == "record":
                    if not entitlement().feature("recording"):
                        raise PermissionError("当前音频环境暂不支持录音")
                    if not self.active:
                        raise ValueError("请先开始变声")
                    if self.recording:
                        self._stop_recording()
                    else:
                        self.recording = RecordingSink(Path(command["path"]), 48000, 2)
                        emit("recording", active=True, path=command["path"])
            except Exception as exc:
                if command.get('command') == 'monitor':
                    key = command.get('output_key')
                    emit('monitor', state='failed', output_key=key if isinstance(key, str) else '',
                        message=str(exc))
                else:
                    emit("error", message=str(exc))

    def _stop_recording(self):
        if self.recording:
            self.recording.close()
            self.recording = None
            emit("recording", active=False)


def main():
    sys.stdout = sys.stderr  # Upstream prints must never corrupt the JSON protocol.
    session = None
    emit("ready", supports_dynamic_monitor=True, supports_speaker_focus=True)
    for line in sys.stdin:
        request = {}
        try:
            if len(line) > 100_000:
                raise ValueError("请求过大")
            request = json.loads(line)
            command = request["command"]
            if command == "probe":
                if session and session.thread.is_alive():
                    raise ValueError("请先停止变声，再重新检测音频设备")
                emit("progress", stage="probe_import", message="正在初始化设备检测组件…")
                import torch
                emit("progress", stage="probe_devices", message="正在读取音频设备…")
                devices = audio_devices(refresh=True)
                emit("progress", stage="probe_accelerators", message="正在检测加速组件…")
                accelerators = inspect_accelerators()
                from .audio_inventory import summarize_audio_devices
                from .voxmod_audio_descriptor import SINK_KIND
                native = {}
                if SINK_KIND in AUDIO_SINK_CAPABILITIES:
                    from .route_adapters import native_feed_capture_inventory
                    native['independent_capture_endpoints'] = native_feed_capture_inventory()
                emit("probe", devices=devices, accelerators=accelerators, torch=torch.__version__, cuda=torch.version.cuda,
                     device_summary=summarize_audio_devices(devices),
                     audio_sink_capabilities=list(AUDIO_SINK_CAPABILITIES), **native)
            elif command == "start":
                if session and (getattr(session, 'cleanup_ok', True) is False
                                or getattr(session, 'reusable', True) is False):
                    raise RuntimeError('上次音频设备清理未完成，必须重启工作进程后再开始变声')
                if session and session.cancel.is_set() and not session.active:
                    session.thread.join(timeout=.5)
                if session and session.thread.is_alive():
                    raise ValueError("请先停止当前变声")
                options = {'noise_rack': request['noise_rack']} if 'noise_rack' in request else {}
                if 'monitor_only' in request:
                    options['monitor_only'] = request['monitor_only']
                if 'speaker_focus' in request:
                    options['speaker_focus'] = request['speaker_focus']
                session = Session(request["settings"], request["asset_root"], audio_sink=request.get('audio_sink'), **options)
                runtime_id = request.get('runtime_component')
                session.runtime_component_id = runtime_id if runtime_id in {'cpu', 'directml', 'cuda11', 'cuda12', 'cuda13'} else None
                session.gpu_activity_diagnostics = request.get('gpu_activity_diagnostics') is True
                emit("state", state="loading")
                # Windows native-extension initialization must run on this thread.
                # Loading FAISS/BLAS from the session thread while stdin is blocked
                # can stall indefinitely; model inference remains on the session thread.
                emit("progress", stage="engine", message="正在初始化本地推理引擎")
                prepare_engine(session.asset_root, session.settings.index_rate)
                session.thread.start()
            elif command == "stop":
                if session:
                    session.cancel.set()
                else:
                    emit("state", state="idle", cleanup_ok=True)
            elif command in {"parameters", "record", "noise_rack", "noise_calibrate", "monitor", "speaker_mode"}:
                if not session or not session.active:
                    raise ValueError("请先开始变声")
                session.commands.put(request)
            elif command == "exit":
                break
            else:
                raise ValueError("未知工作进程请求")
        except Exception as exc:
            emit("error", message=str(exc))
            if request.get("command") == "start" and (not session or not session.thread.is_alive()):
                cleanup_ok = not (session and (getattr(session, 'cleanup_ok', True) is False
                                               or getattr(session, 'reusable', True) is False))
                emit("state", state="idle", cleanup_ok=cleanup_ok)
    if session:
        session.cancel.set()
        if session.thread.ident is not None:
            session.thread.join(timeout=15)
