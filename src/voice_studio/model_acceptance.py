"""Bounded complete-model load test; no microphone, stream or network access."""
import hashlib
import math
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace


def run(root, output, *, backend='auto', index=-1, f0method='rmvpe', seconds=30,
        voice='both', input_wav=None, past_context_seconds=.5, block_ms=200):
    from .domain import FREE_MODELS
    if (backend not in ('auto', 'cpu', 'directml', 'cuda11', 'cuda12', 'cuda13')
            or f0method not in ('rmvpe', 'fcpe', 'pm') or type(index) is not int or index < -1
            or type(seconds) not in (int, float) or not math.isfinite(seconds) or not 5 <= seconds <= 600
            or voice not in ('both', *FREE_MODELS)
            or type(past_context_seconds) not in (int, float) or not math.isfinite(past_context_seconds)
            or not .5 <= past_context_seconds <= 2.5
            or type(block_ms) is not int or block_ms not in (80,100,120,160,200,240,320,400,480)):
        raise ValueError('Invalid bounded model acceptance settings')
    root, output = Path(root).resolve(strict=True), Path(output).absolute()
    if output.exists():
        raise ValueError('Fresh acceptance output directory required')
    output.mkdir(parents=True)
    os.environ.update(VOICE_STUDIO_USER_DATA=str(output/'state'),
        VOICE_STUDIO_ASSETS=str(root.parent/'assets'), RVC_CUDA_GRAPH='0',
        HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1')
    import numpy as np
    import torch
    import soundfile as sf
    from scipy.signal import resample_poly
    from . import domain
    from .domain import AudioSettings, atomic_json
    from .compat_offline import verify_resources
    from .model_store import verify_model
    from .worker import Session
    from .stream_recovery import StreamRecovery
    from .voice_quality import OutputLevelProcessor
    from .gpu_activity import GpuActivitySampler
    domain.app_root = lambda: root
    report = dict(schema='voxmod-complete-model-acceptance-v2', backend_requested=backend,
        index_requested=index, f0_requested=f0method, wall_seconds_requested=seconds,
        past_context_seconds_requested=past_context_seconds, block_ms_requested=block_ms,
        audio_opened=False, network_required=False, listening_review_completed=False,
        obs_tested=False, physical_latency_measured=False, cases=[], passed=False)
    try:
        verify_resources(root)
        models = [m for m in domain.read_catalog() if m.free and (voice == 'both' or m.id == voice)]
        if {m.id for m in models} != (FREE_MODELS if voice == 'both' else {voice}):
            raise ValueError('Required bundled voices are missing')
        source_path = Path(input_wav) if input_wav else root/'data/previews'/models[0].preview
        if not source_path.is_file() or not 0 < source_path.stat().st_size <= 128*1024*1024:
            raise ValueError('A bounded WAV input is required')
        metadata = sf.info(source_path)
        if not 8000 <= metadata.samplerate <= 192000 or not 1 <= metadata.channels <= 8:
            raise ValueError('Unsupported acceptance input audio format')
        source, rate = sf.read(source_path, frames=metadata.samplerate*30, dtype='float32', always_2d=True)
        source = source.mean(axis=1)
        if not source.size or not np.isfinite(source).all() or np.max(np.abs(source)) > 1:
            raise ValueError('Acceptance input must contain finite normalized audio')
        divisor = math.gcd(rate, 48000)
        source = resample_poly(source, 48000//divisor, rate//divisor).astype(np.float32)
        report.update(input_sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
            input_file=str(source_path.resolve()), source_seconds_used=len(source)/48000,
            torch=torch.__version__, compiled_cuda=torch.version.cuda)
        for model in models:
            session, sampler = None, None
            row = dict(model_id=model.id, passed=False)
            try:
                verify_model(model)
                session = Session.__new__(Session)
                session.settings = AudioSettings(component=backend, device_index=index,
                    model_id=model.id, f0method=f0method, extra_time=past_context_seconds,
                    block_time=block_ms/1000)
                session.model, session.asset_root = model, str(root.parent/'assets')
                session.cancel = threading.Event()
                session.noise_rack_config = None
                import sys
                runtime = Path(sys.executable).parent.name
                session.runtime_component_id = runtime if runtime in ('cpu','directml','cuda11','cuda12','cuda13') else None
                session._select_and_prepare_backend(np, torch)
                session._begin_live_evidence()
                kernel = session.kernel
                frames = kernel.block_frame
                requested_history_ms = round(past_context_seconds*100)*10
                effective_history_ms = kernel.extra_frame/48
                row.update(past_context_ms_requested=requested_history_ms,
                    past_context_ms_actual=effective_history_ms,
                    block_ms_requested=block_ms)
                if effective_history_ms != requested_history_ms:
                    raise RuntimeError('Requested past context was not applied to the kernel')
                recovery = StreamRecovery(kernel, 2)
                levels = OutputLevelProcessor()
                sampler = GpuActivitySampler(enabled=os.name == 'nt', interval=1.).start()
                session.gpu_activity_sampler = sampler
                padded = np.pad(source, (0, (-len(source))%frames + 2*frames))
                durations, stages, peak, blocks = [], [], 0., 0
                recorded = []
                started = time.monotonic()
                while time.monotonic()-started < seconds:
                    offset = blocks*frames % len(padded)
                    data = padded[offset:offset+frames, None]
                    before = time.perf_counter()
                    result = levels.process(recovery.process(data, sample_position=blocks*frames), input_audio=data)
                    durations.append((time.perf_counter()-before)*1000)
                    stages.append(dict(kernel.timings_ms))
                    peak = max(peak, float(np.max(np.abs(result))))
                    if blocks < len(padded)//frames: recorded.append(result.copy())
                    blocks += 1
                evidence = session._execution_snapshot()
                requested_gpu = backend in ('directml','cuda11','cuda12','cuda13')
                if not evidence or not evidence['model_tensor_path_verified']:
                    raise RuntimeError('Completed model tensor path is unverified')
                if requested_gpu and evidence['backend'] == 'CPU':
                    raise RuntimeError('Explicit GPU acceptance cannot pass on CPU')
                if not blocks or peak <= 1e-8:
                    raise RuntimeError('Acceptance output is silent')
                if recorded:
                    sf.write(output/(model.id+'.wav'), np.concatenate(recorded), 48000, subtype='PCM_16')
                over_budget = sum(t>frames/48 for t in durations)
                row.update(passed=over_budget == 0, model_execution_passed=True,
                    real_time_budget_passed=over_budget == 0,
                    blocks=blocks, block_ms=frames/48,
                    wall_seconds=time.monotonic()-started, processed_audio_seconds=blocks*frames/48000,
                    p50_ms=float(np.median(durations)), p95_ms=float(np.quantile(durations,.95)),
                    p99_ms=float(np.quantile(durations,.99)), over_budget_blocks=over_budget,
                    rtf=float(np.mean(durations)/(frames/48)), peak=peak, execution=evidence,
                    recovery=recovery.snapshot(), output_levels=levels.snapshot(),
                    stage_p50_ms={key:float(np.median([s[key] for s in stages])) for key in stages[-1]},
                    quality_scope='First input pass only; requires human review',
                    recorded_audio_seconds=sum(len(a) for a in recorded)/48000,
                    index_protection_exercised=False, target_speaker_enhancement_exercised=False)
                if over_budget:
                    row.update(error_type='RealtimeBudgetExceeded',
                        error=f'{over_budget} completed blocks exceeded the {frames/48:g} ms deadline')
                    row.setdefault('rejection_reasons', []).append(dict(
                        error_type=row['error_type'], error=row['error']))
                if evidence['backend'] != 'CPU' and evidence.get('driver_gpu_activity_verified') is not True:
                    row.update(passed=False, error_type='UnverifiedGpuActivity',
                        error='Model tensor placement passed, but driver GPU activity is unconfirmed')
                    row.setdefault('rejection_reasons', []).append(dict(
                        error_type=row['error_type'], error=row['error']))
            except Exception as error:
                row.update(error_type=type(error).__name__, error=str(error),
                    backend_attempts=getattr(session,'backend_attempts',[]),
                    backend_preflight_rejections=getattr(session,'backend_rejections',[]))
            finally:
                if sampler: sampler.stop()
                kernel = getattr(session,'kernel',None)
                for name in ('input_denoiser','output_denoiser'):
                    processor = getattr(kernel,name,None)
                    if processor: processor.close()
            report['cases'].append(row)
        report['passed'] = bool(report['cases']) and all(row['passed'] for row in report['cases'])
    except Exception as error:
        report.update(error_type=type(error).__name__, error=str(error))
    finally:
        atomic_json(output/'report.json', report)
    return report
