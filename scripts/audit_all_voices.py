"""Bounded, isolated CUDA validation of all bundled checkpoints.

Writes diagnostic WAV/JSON only under docs/verification/all-voices-cuda13.
Retained inputs and catalog/model assets are read-only. No devices or SAPI.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "docs/verification/all-voices-cuda13"
NUOMI = "rvc_1e06a35d8669464f72e4"
REFERENCES = {"male_reference": "free_male-preview4.wav",
              "nuomi_reference": NUOMI + "-preview4.wav"}


def digest(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(chunk)
    return result.hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temp, path)


def asset_snapshot():
    paths = [ROOT / 'data/catalog.json', *(ROOT / 'data/models').glob('*.pth'),
             *(ROOT / 'data/previews').glob('*.wav')]
    return {str(p.relative_to(ROOT)): dict(bytes=p.stat().st_size, sha256=digest(p))
            for p in sorted(paths)}


def worker(model_id, context=1.5, only_case=None, ablation='full'):
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'engine'), str(ROOT / 'scripts')]
    os.environ.update(VOICE_STUDIO_ASSETS=str(ROOT / 'assets'), HF_HUB_OFFLINE='1',
        TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', RVC_CUDA_GRAPH='0',
        OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')
    import numpy as np
    import soundfile as sf
    import torch
    from scipy.signal import resample_poly
    from voice_studio.domain import read_catalog, content_profile
    from voice_studio.model_store import resolve_models, verify_model
    from voice_studio.worker import prepare_engine, configure_inference_precision, cuda_precision_snapshot
    from voice_studio.acceleration_evidence import module_placement
    from voice_studio.stream_recovery import StreamRecovery
    from voice_studio.voice_quality import OutputLevelProcessor
    from diagnose_voice_quality import analyze_samples, analyze_aligned_envelopes
    from prepare_voice_assets import analyze_wav

    if not torch.cuda.is_available():
        raise RuntimeError('CUDA required: no CPU fallback is allowed for this audit')
    models = {m.id: m for m in resolve_models(read_catalog(ROOT / 'data/catalog.json'))}
    model = models[model_id]
    verify_model(model)
    primary = context == 1.5 and only_case is None and ablation == 'full'
    target = (AUDIT / 'models' / model_id if primary else AUDIT / 'controls' /
              (model_id + '-' + str(only_case or 'both') + '-h' + str(int(context * 10)) + '-' + ablation))
    if target.exists():
        raise FileExistsError('Diagnostic output already exists: ' + str(target))
    target.mkdir(parents=True)
    report = dict(model_id=model.id, display_name=model.name, checkpoint_sha256=model.sha256,
        checkpoint_file=Path(model.weights).name, checkpoint_binding_verified=True,
        catalog_version=model.version, catalog_sample_rate=model.sample_rate,
        context_seconds=context, precision='float32', ablation=ablation,
        selected_reference=only_case, status='running', cases=[],
        subjective_naturalness_certified=False, listening_review_completed=False,
        product_audition_approved=False, audio_devices_opened=False, network_used=False)
    report_path = target / 'report.json'
    write_json(report_path, report)
    device = torch.device('cuda:0')
    dtype, policy = configure_inference_precision(torch, device, torch.float16, 'float32')
    Kernel = prepare_engine(ROOT / 'assets')
    kernel = Kernel()
    kernel.config = SimpleNamespace(device=device, is_half=False, directml_cpu_pitch=False,
                                    pitch_protection='off')
    config = dict(pth_path=model.weights, index_path='', pitch=0, formant=0,
        index_rate=0, rms_mix_rate=1, block_time=.2, crossfade_time=.04, extra_time=context,
        threhold=-55, I_noise_reduce=True, O_noise_reduce=False, denoise_strength=.75,
        f0method='rmvpe', noise_rack=None, quality_alignment=True,
        content_profile=content_profile(model.sha256), tail_protection=True)
    kernel.gui_config = SimpleNamespace(**config)
    kernel.function = 'vc'
    kernel.get_device_samplerate = lambda: 48000
    kernel.get_device_channels = lambda: 2
    cases = [(label, filename, 0) for label, filename in REFERENCES.items()]
    if primary and model_id == NUOMI:
        cases.append(('cross_register_up12', REFERENCES['male_reference'], 12))
    if primary and model_id == 'free_male':
        cases.append(('cross_register_down12', REFERENCES['nuomi_reference'], -12))
    if only_case is not None:
        cases = [item for item in cases if item[0] == only_case]

    def select_diagnostic_path():
        # Test objects only: production kernel/source/model files are unchanged.
        if ablation == 'calibration_off':
            kernel.articulation = None  # Existing condition also bypasses content gain.
        elif ablation == 'contour_off' and kernel.articulation is not None:
            # Retain the existing content-gain condition while isolating the
            # downstream contour. This identity object is never used by the app.
            kernel.articulation = SimpleNamespace(process=lambda reference, mono, following=(): mono)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            kernel.setup()
        report.update(actual_version=kernel.rvc.version, actual_sample_rate=kernel.rvc.tgt_sr,
            uses_f0=bool(kernel.rvc.if_f0), runtime=dict(torch=torch.__version__,
            torchaudio=__import__('torchaudio').__version__, cuda=torch.version.cuda,
            device_name=torch.cuda.get_device_name(0)), precision_policy=policy)
        for label, filename, pitch in cases:
            started = time.perf_counter()
            source_path = ROOT / 'data/previews' / filename
            source, rate = sf.read(source_path, dtype='float32', always_2d=True)
            source = source.mean(axis=1)
            if not 1 <= len(source) / rate <= 15:
                raise ValueError('Audit source must contain 1–15 seconds')
            factor = math.gcd(rate, 48000)
            source = resample_poly(source, 48000 // factor, rate // factor).astype(np.float32)
            padded = np.pad(source, (0, (-len(source)) % kernel.block_frame + 2 * kernel.block_frame))
            kernel.gui_config.pitch = pitch
            kernel.rvc.change_key(pitch)
            torch.manual_seed(0)
            torch.cuda.manual_seed_all(0)
            with contextlib.redirect_stdout(io.StringIO()):
                kernel.reset_stream()
                select_diagnostic_path()
                for i in range(8):
                    start = i * kernel.block_frame
                    kernel.process(padded[start:start + kernel.block_frame, None])
                kernel.reset_stream()
                select_diagnostic_path()
                kernel.execution_evidence.begin_live()
                torch.manual_seed(0)
                torch.cuda.manual_seed_all(0)
                recovery, levels = StreamRecovery(kernel, 2), OutputLevelProcessor()
                output, aligned, timings, similarities, gains, pitch_frames = [], [], [], [], [], []
                decoder_over = decoder_samples = 0
                torch.cuda.reset_peak_memory_stats(device)
                for start in range(0, len(padded), kernel.block_frame):
                    block = padded[start:start + kernel.block_frame, None]
                    tick = time.perf_counter()
                    converted = recovery.process(block, sample_position=start)
                    decoder_over += int(np.count_nonzero(np.abs(converted) >= .999))
                    decoder_samples += converted.size
                    converted = levels.process(converted, input_audio=block)
                    timings.append((time.perf_counter() - tick) * 1000)
                    if not np.isfinite(converted).all():
                        raise ValueError('Nonfinite audited audio')
                    output.append(converted[:, 0].copy())
                    offset = kernel.extra_frame + int(kernel.sola_offset_samples)
                    aligned.append(kernel.input_wav[offset:offset + kernel.block_frame].copy())
                    similarities.append(kernel.sola_similarity)
                    gains.append(kernel.content_gain)
                    if kernel.rvc.if_f0:
                        p_len = len(kernel.input_wav_res) // 160
                        first = offset // 480
                        trajectory = kernel.rvc.cache_pitchf[-p_len:][first:first + kernel.block_frame // 480]
                        pitch_frames.extend(trajectory.detach().cpu().numpy().astype(float).tolist())
            audio, reference = np.concatenate(output), np.concatenate(aligned)
            path = target / (label + '.wav')
            sf.write(path, audio, 48000, subtype='PCM_16')
            artifacts = analyze_samples(audio, 48000, block_seconds=.2)
            envelope = analyze_aligned_envelopes(reference, audio, 48000,
                output_delay_samples=levels.guard.latency_frames)
            acoustic, _ = analyze_wav(path)
            acoustic['checkpoint_correspondence_verified'] = True
            execution = kernel.execution_evidence.snapshot()
            rmvpe = (module_placement(kernel.rvc.model_rmvpe.model) if kernel.rvc.if_f0 else None)
            placements = [*execution['models'].values(), *([rmvpe] if rmvpe else [])]
            if (not execution['model_tensor_path_verified'] or any(
                p['devices'] != ['cuda:0'] or p['dtypes'] != ['float32'] for p in placements)):
                raise RuntimeError('Actual model CUDA FP32 placement did not match the audit policy')
            math_state = cuda_precision_snapshot(torch)
            if not math_state['tf32_disabled']:
                raise RuntimeError('TF32 unexpectedly enabled during FP32 audit')
            f0 = np.array(pitch_frames, dtype=float)
            positive = f0[f0 > 0]
            summary = dict(samples=len(timings), p50_ms=float(np.percentile(timings, 50)),
                p95_ms=float(np.percentile(timings, 95)), max_ms=max(timings),
                blocks_over_200ms=sum(x >= 200 for x in timings))
            row = dict(case=label, status='complete', input=filename, input_sha256=digest(source_path),
                output=str(path.relative_to(ROOT)), output_sha256=digest(path), pitch_semitones=pitch,
                completed_timing_summary=summary, completed_block_timings_ms=timings,
                output_artifacts=artifacts, aligned_envelope=envelope, output_acoustic=acoustic,
                actual_rmvpe_f0=dict(voiced_fraction=float(np.mean(f0 > 0)) if len(f0) else None,
                    positive_p10_p50_p90_hz=np.percentile(positive, [10, 50, 90]).tolist() if len(positive) else [],
                    frames=pitch_frames), execution=execution, rmvpe_parameters=rmvpe,
                actual_cuda_math=math_state,
                articulation_enabled=kernel.articulation is not None and ablation == 'full',
                content_calibration_condition_enabled=kernel.articulation is not None,
                diagnostic_ablation=ablation,
                content_gain_min=min(gains), content_profile=content_profile(model.sha256),
                sola_similarity_min=min(x for x in similarities if x is not None),
                decoder_near_full_scale_fraction=decoder_over / max(1, decoder_samples),
                output_levels=levels.snapshot(), recovery=recovery.snapshot(),
                peak_cuda_allocated_bytes=torch.cuda.max_memory_allocated(device),
                wall_seconds=round(time.perf_counter() - started, 3),
                listening_review_completed=False, subjective_naturalness_certified=False)
            if row['recovery']['invalid_render_blocks']:
                row['status'] = 'failed_invalid_render'
            report['cases'].append(row)
            write_json(report_path, report)
        report['status'] = ('complete' if all(x['status'] == 'complete' for x in report['cases']) else 'failed')
    except Exception as error:
        report.update(status='failed', error_type=type(error).__name__, error=str(error))
        raise
    finally:
        for name in ('input_denoiser', 'output_denoiser'):
            processor = getattr(kernel, name, None)
            if processor:
                processor.close()
        write_json(report_path, report)
    return report['status'] == 'complete'


def run_all():
    if AUDIT.exists():
        raise FileExistsError('Refusing to overwrite existing audit: ' + str(AUDIT))
    catalog = json.loads((ROOT / 'data/catalog.json').read_text(encoding='utf-8'))
    models = catalog['models']
    if len(models) != 65 or len({x['id'] for x in models}) != 65:
        raise ValueError('This bounded audit requires exactly 65 unique bundled models')
    for name in REFERENCES.values():
        if not (ROOT / 'data/previews' / name).is_file():
            raise FileNotFoundError(name)
    AUDIT.mkdir(parents=True)
    started = time.perf_counter()
    before = asset_snapshot()
    write_json(AUDIT / 'assets-before.json', before)
    report = dict(schema_version=1, status='running', expected_models=65, expected_cases=132,
        references=REFERENCES, cases=[], model_runs=[], source_provenance='Retained original previews; human-recording origin unverified',
        subjective_naturalness_certified=False, listening_review_completed=False,
        original_assets_modified=False, audio_devices_opened=False, network_used=False,
        configuration=dict(component='cuda13', precision='float32', context_seconds=1.5,
                           block_seconds=.2, crossfade_seconds=.04, f0='rmvpe'))
    for index, model in enumerate(models):
        model_id = model['id']
        command = [sys.executable, '-X', 'utf8', '-u', str(Path(__file__).resolve()), '--model-id', model_id]
        try:
            result = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=90, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            write_log = result.stdout
            exit_code = result.returncode
            error = None if exit_code == 0 else 'child_failed_exit_' + str(exit_code)
        except subprocess.TimeoutExpired as exc:
            write_log, exit_code, error = exc.stdout or b'', None, 'model_child_timeout_90s'
        log = AUDIT / 'logs' / (model_id + '.txt')
        log.parent.mkdir(exist_ok=True)
        log.write_bytes(write_log)
        path = AUDIT / 'models' / model_id / 'report.json'
        item = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else None
        complete = exit_code == 0 and item and item.get('status') == 'complete'
        report['model_runs'].append(dict(model_id=model_id, exit_code=exit_code, error=error,
            status='complete' if complete else 'failed', report=str(path.relative_to(ROOT)) if item else None))
        if item:
            report['cases'].extend(dict(row, model_id=model_id, display_name=model['name'],
                checkpoint_sha256=model['sha256']) for row in item.get('cases', []))
        write_json(AUDIT / 'report.json', report)
        print(json.dumps(dict(models_finished=index + 1, models_total=65, model_id=model_id,
                              status=report['model_runs'][-1]['status'], cases=len(report['cases']))), flush=True)
    after = asset_snapshot()
    write_json(AUDIT / 'assets-after.json', after)
    report.update(asset_hashes_unchanged=before == after, original_assets_modified=before != after,
        modified_asset_paths=sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k)),
        wall_seconds=round(time.perf_counter() - started, 3))
    report['status'] = ('complete' if len(report['cases']) == 132 and before == after
        and all(x['status'] == 'complete' for x in report['model_runs']) else 'failed')
    write_json(AUDIT / 'report.json', report)
    return report['status'] == 'complete'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-all-voices', action='store_true')
    parser.add_argument('--model-id')
    parser.add_argument('--control-context', type=float, choices=[.5, 1.5], default=1.5)
    parser.add_argument('--reference', choices=list(REFERENCES))
    parser.add_argument('--ablation', choices=['full', 'calibration_off', 'contour_off'], default='full')
    args = parser.parse_args()
    if args.model_id:
        success = worker(args.model_id, args.control_context, args.reference, args.ablation)
    elif args.run_all_voices:
        success = run_all()
    else:
        parser.error('Choose --run-all-voices to run the bounded 65-model offline audit')
    raise SystemExit(0 if success else 1)
