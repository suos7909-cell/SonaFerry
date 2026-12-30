"""Apple Silicon RVC engine and bounded Core Audio streaming session."""
import os
import math
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from .domain import app_root, read_catalog, Entitlements, require_model
from .model_store import verify_model


def asset_status(assets, model):
    root = Path(assets) if assets else None
    missing = []
    for relative in ('hubert_base/config.json', 'hubert_base/preprocessor_config.json', 'rmvpe/rmvpe.pt'):
        if root is None or not (root / relative).is_file():
            missing.append(relative)
    if root is None or not any((root / 'hubert_base' / name).is_file() for name in ('model.safetensors', 'pytorch_model.bin')):
        missing.append('hubert_base/model.safetensors 或 pytorch_model.bin')
    if not model.installed:
        missing.append(model.name + ' 模型文件')
    elif Path(model.weights).stat().st_size != model.size_bytes:
        missing.append(model.name + ' 模型大小不符')
    if not (app_root() / 'data/native/librnnoise.dylib').is_file():
        missing.append('Apple Silicon RNNoise 原生库')
    return dict(ready=not missing, missing=missing, model_id=model.id, model_hash_verified=False)


def select_backend(choice, torch):
    if choice not in ('cpu', 'mps'):
        raise ValueError('Mac 推理后端仅支持 CPU 或 MPS')
    if choice == 'mps' and not torch.backends.mps.is_available():
        raise RuntimeError('当前 MPS 不可用，请选择 CPU')
    device = torch.device(choice)
    if choice == 'mps':
        value = (torch.ones(8, device=device, dtype=torch.float32) * 2).cpu()
        if not torch.all(value == 2).item():
            raise RuntimeError('MPS 计算检查失败，请选择 CPU')
    return device


def load_kernel(config, channels=2):
    controls = voice_controls(config)
    models = read_catalog()
    model = next((row for row in models if row.id == config['model_id']), None)
    if model is None:
        raise ValueError('音色目录中没有此模型')
    require_model(Entitlements(), model)
    report = asset_status(config.get('assets'), model)
    if not report['ready']:
        raise FileNotFoundError('仍缺少：' + '、'.join(report['missing']))
    verify_model(model)  # Must precede every checkpoint load.
    pitch = config.get('pitch', 0)
    block = config.get('block_ms', 240)
    if type(pitch) is not int or not -24 <= pitch <= 24 or type(block) is not int or block not in (80, 100, 120, 160, 200, 240, 320, 400, 480):
        raise ValueError('无效的音调或缓冲设置')
    assets = str(Path(config['assets']).resolve(strict=True))
    os.environ['VOICE_STUDIO_ASSETS'] = assets
    os.environ['RVC_CUDA_GRAPH'] = '0'
    import torch
    from infer import hubert
    from .kernel import RealtimeKernel
    device = select_backend(config.get('backend', 'cpu'), torch)
    torch.set_num_threads(4 if device.type == 'cpu' else 1)
    hubert.HUBERT_MODEL_PATH = Path(assets) / 'hubert_base'
    hubert.hubert_audio_requires_normalization.cache_clear()
    kernel = RealtimeKernel()
    kernel.config = SimpleNamespace(device=device, is_half=False, pitch_protection=controls['pitch_protection'])
    kernel.gui_config = SimpleNamespace(pth_path=model.weights, index_path='', pitch=pitch, formant=controls['formant'],
        index_rate=0, rms_mix_rate=controls['rms_mix_rate'], block_time=block / 1000, crossfade_time=.04,
        extra_time=.5, threhold=controls['threshold'], I_noise_reduce=controls['input_denoise'], O_noise_reduce=False,
        denoise_strength=controls['denoise_strength'], f0method='rmvpe', sr_type='sr_device',
        quality_alignment=controls['quality_guard'], tail_protection=controls['tail_protection'])
    kernel.function = 'vc'
    kernel.get_device_samplerate = lambda: 48000
    kernel.get_device_channels = lambda: channels
    kernel.setup()
    if controls['quality_guard']:
        from .voice_quality import OutputPeakGuard
        kernel.output_guard = OutputPeakGuard()
    return kernel


def voice_controls(config):
    values = dict(formant=0., rms_mix_rate=1., threshold=-60., input_denoise=True,
                  denoise_strength=.5, quality_guard=True, tail_protection=True, pitch_protection='off')
    for name, low, high in (('formant', -6, 6), ('rms_mix_rate', 0, 1),
                           ('threshold', -60, -20), ('denoise_strength', 0, 1)):
        value = config.get(name, values[name])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError('无效的声音设置：' + name)
        values[name] = float(value)
    for name in ('input_denoise', 'quality_guard', 'tail_protection'):
        value = config.get(name, values[name])
        if type(value) is not bool:
            raise ValueError('无效的声音开关：' + name)
        values[name] = value
    values['pitch_protection'] = config.get('pitch_protection', 'off')
    if values['pitch_protection'] not in ('off', 'natural', 'strong'):
        raise ValueError('无效的音高保护方案')
    return values


def validated_output(kernel, samples, channels, *, recovery=None, sample_position=None):
    import numpy as np
    output = np.asarray(recovery.process(samples, sample_position=sample_position)
        if recovery is not None else kernel.process(samples), dtype=np.float32)
    if output.shape != (kernel.block_frame, channels) or not np.isfinite(output).all():
        raise RuntimeError('推理返回了无效音频，已停止输出')
    guard = getattr(kernel, 'output_guard', None)
    return guard.process(output) if guard is not None else np.clip(output, -1, 1)


def output_pool(frames, channels):
    from .audio_pool import BlockPool
    # Bound startup/rebuffer headroom, retaining it through FIFO playback.
    # This is extra buffering, not a claim about physical end-to-end latency.
    return BlockPool(frames, channels, playback_reserve_frames=min(frames // 2, 5760))


def check_generators(directory):
    """Real checkpoint compatibility with synthetic features, without audio I/O."""
    from .model_store import attach_directory
    free = [row for row in read_catalog() if row.free]
    attach_directory(directory, free)
    import torch
    from infer.rtrvc import get_synthesizer
    torch.set_num_threads(4)
    results = []
    for model in (row for row in read_catalog() if row.free):
        require_model(Entitlements(), model)
        verify_model(model)
        for backend in ('cpu', 'mps'):
            if backend == 'mps' and not torch.backends.mps.is_available():
                continue
            started = time.perf_counter()
            device = select_backend(backend, torch)
            network, checkpoint = get_synthesizer(model.weights, device=device)
            dimension = 256 if checkpoint.get('version', 'v1') == 'v1' else 768
            features = torch.zeros((1, 40, dimension), device=device)
            length = torch.tensor([40], dtype=torch.long, device=device)
            speaker = torch.zeros(1, dtype=torch.long, device=device)
            with torch.inference_mode():
                if checkpoint.get('f0', 1):
                    output = network.infer(features, length,
                        torch.ones((1, 40), dtype=torch.long, device=device),
                        torch.zeros((1, 40), device=device), speaker, 10, 10, 10)[0]
                else:
                    output = network.infer(features, length, speaker, 10, 10, 10)[0]
                samples = output.detach().cpu()
            if not torch.isfinite(samples).all().item() or not samples.numel():
                raise RuntimeError('RVC 生成器数值检查失败')
            results.append(dict(model_id=model.id, sha256=model.sha256, backend=backend,
                finite=True, shape=list(samples.shape), elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                synthetic_features=True, full_voice_pipeline=False, audio_streams_opened=False))
            del network, checkpoint, output, samples, features
            if backend == 'mps':
                torch.mps.empty_cache()
    return results


class MacSession:
    def __init__(self, config, emit, *, kernel_factory=load_kernel, audio_module=None, device_provider=None):
        self.config, self.emit = dict(config), emit
        self.kernel_factory, self.audio_module, self.device_provider = kernel_factory, audio_module, device_provider
        self.cancel = threading.Event()
        self.cleanup_ok = True
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()

    def run(self):
        import numpy as np
        from . import macos_audio
        from .audio_pool import BlockPool
        from .audio_streams import open_audio_streams, close_audio_streams, AudioStreamOpenCancelled
        from .performance import RollingTimings
        from .stream_recovery import StreamRecovery
        streams, kernel, recovery = [], None, None
        cleanup_error = None
        try:
            if self.audio_module is None:
                import sounddevice as sd
            else:
                sd = self.audio_module
            rows = (self.device_provider or macos_audio.devices)()
            microphone, output = macos_audio.validate_route(rows, self.config)
            channels = min(2, output['max_output_channels'])
            self.emit('progress', message='正在校验模型并加载本地推理…')
            kernel = self.kernel_factory(self.config, channels=channels)
            frames = kernel.block_frame
            for _ in range(2):
                if self.cancel.is_set():
                    return
                validated_output(kernel, np.zeros((frames, 1), dtype=np.float32), channels)
            kernel.reset_stream()
            recovery = StreamRecovery(kernel, channels=channels)
            if self.cancel.is_set():
                return
            inputs, outputs = BlockPool(frames, 1), output_pool(frames, channels)
            statuses = [0]
            def prepare_attempt():
                nonlocal inputs, outputs
                inputs, outputs = BlockPool(frames, 1), output_pool(frames, channels)
            def capture(data, count, times, status):
                if status:
                    statuses[0] += 1
                    inputs.mark_input_gap()
                inputs.produce_chunk(data, captured_at=time.perf_counter())
            def playback(data, count, times, status):
                if status:
                    statuses[0] += 1
                outputs.render_chunk(data)
            common = dict(samplerate=48000, blocksize=480, dtype='float32')
            specs = [dict(name='input', kind='InputStream', kwargs=dict(common, device=microphone['index'], channels=1, callback=capture)),
                     dict(name='output', kind='OutputStream', kwargs=dict(common, device=output['index'], channels=channels, callback=playback))]
            streams, info = open_audio_streams(sd, specs, self.cancel, before_attempt=prepare_attempt)
            info['playback_reserve_ms'] = outputs.playback_reserve_frames / 48
            self.emit('state', state='running', virtual_output=output['virtual'], stream_info=info)
            reported, late, over_budget = time.monotonic(), 0, 0
            timings = RollingTimings()
            while not self.cancel.is_set():
                if any(not stream.active for stream in streams):
                    raise RuntimeError('音频设备已断开，已停止变声，请刷新设备')
                block = inputs.take_latest()
                if block is None:
                    self.cancel.wait(.002)
                    continue
                index, data = block
                started = time.perf_counter()
                try:
                    processed = validated_output(kernel, data, channels, recovery=recovery,
                                                 sample_position=inputs.sample_positions[index])
                finally:
                    inputs.release(index)
                elapsed = (time.perf_counter() - started) * 1000
                timings.append(elapsed)
                over_budget += int(elapsed > frames / 48)
                if not self.cancel.is_set():
                    outputs.produce(processed)
                late = late + 1 if elapsed > frames / 48 else 0
                if late >= 6:
                    raise RuntimeError('持续处理过慢，已停止输出。请使用稳定缓冲或切换推理后端')
                if time.monotonic() - reported >= 1:
                    self.emit('metrics', inference_ms=round(elapsed, 2), input_dropped=inputs.dropped,
                              output_dropped=outputs.dropped, output_underruns=outputs.underruns,
                              callback_status=statuses[0], block_ms=frames / 48,
                              playback_reserve_ms=outputs.playback_reserve_frames / 48,
                              input_level=float(np.max(np.abs(data))), output_level=float(np.max(np.abs(processed))),
                              output_reduction_db=round(getattr(getattr(kernel, 'output_guard', None), 'reduction_db', 0.), 2),
                              rolling_timings=timings.snapshot(), over_budget_blocks=over_budget,
                              stream_recovery=recovery.snapshot(),
                              rvc_stage_host_ms=getattr(getattr(kernel, 'rvc', None), 'timings_ms', {}),
                              stage_timings_ms={key: round(value, 3) for key, value in
                                                getattr(kernel, 'timings_ms', {}).items()})
                    reported = time.monotonic()
        except AudioStreamOpenCancelled:
            pass
        except Exception as error:
            details = {'stream_recovery': recovery.snapshot()} if recovery else {}
            self.emit('error', message=str(error), **details)
        finally:
            self.cancel.set()
            try:
                close_audio_streams(streams)
            except Exception as error:
                cleanup_error = str(error)
                self.emit('error', message=cleanup_error)
            if kernel is not None:
                for name in ('input_denoiser', 'output_denoiser'):
                    denoiser = getattr(kernel, name, None)
                    if denoiser:
                        try:
                            denoiser.close()
                        except Exception as error:
                            cleanup_error = str(error)
                            self.emit('error', message=cleanup_error)
            self.cleanup_ok = cleanup_error is None
            self.emit('state', state='idle', cleanup_ok=self.cleanup_ok)
