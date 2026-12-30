"""Validate the complete local Mac voice pipeline against a WAV, without audio devices."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import time


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, required=True)
    parser.add_argument('--models', type=Path, required=True)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True, help='New directory; existing directories are rejected')
    parser.add_argument('--model', choices=('free_male', 'free_female'), required=True)
    parser.add_argument('--backend', choices=('cpu', 'mps'), required=True)
    parser.add_argument('--seconds', type=float, default=4)
    parser.add_argument('--pitch', type=int, default=0)
    parser.add_argument('--block-ms', type=int, choices=(160, 240, 320), default=240)
    parser.add_argument('--legacy-quality', action='store_true', help='Compare the previous .75 denoise and unguarded overlap/output path')
    parser.add_argument('--seed', type=int, default=1234)
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or not 0 < args.seconds <= 30:
        parser.error('--seconds must be finite and between 0 and 30')
    if not -24 <= args.pitch <= 24:
        parser.error('--pitch must be between -24 and 24')
    if args.output_dir.exists():
        parser.error('--output-dir already exists; choose a new directory')
    args.output_dir.mkdir(parents=True)
    os.environ.update(VOICE_STUDIO_USER_DATA=str(args.output_dir / 'state'),
                      VOICE_STUDIO_ASSETS=str(args.assets.resolve()),
                      NUMBA_CACHE_DIR=str(args.output_dir / 'numba-cache'),
                      HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
                      RVC_CUDA_GRAPH='0')
    import numpy as np
    import torch
    torch.manual_seed(args.seed)
    if torch.backends.mps.is_available():
        torch.mps.manual_seed(args.seed)
    import soundfile as sf
    from scipy.signal import resample_poly
    from voice_studio.domain import read_catalog
    from voice_studio.model_store import attach_directory
    from voice_studio.macos_engine import load_kernel, validated_output

    report = dict(schema='voxmod-mac-voice-pipeline-check-v1', model_id=args.model,
                  backend=args.backend, block_ms=args.block_ms, pitch=args.pitch,
                  audio_streams_opened=False, physical_latency_measured=False,
                  quality_review_completed=False, passed=False)
    report.update(quality_profile='legacy' if args.legacy_quality else 'natural-v1', seed=args.seed)
    kernel = None
    try:
        metadata = sf.info(str(args.input))
        if metadata.channels < 1 or metadata.channels > 8 or not 8000 <= metadata.samplerate <= 192000:
            raise ValueError('Unsupported input WAV channel count or sample rate')
        source, sample_rate = sf.read(str(args.input), frames=math.ceil(args.seconds * metadata.samplerate),
                                      dtype='float32', always_2d=True)
        source = source.mean(axis=1, dtype=np.float32)
        if not source.size or not np.isfinite(source).all() or np.max(np.abs(source)) > 1:
            raise ValueError('Input must contain finite audio in [-1, 1]')
        divisor = math.gcd(sample_rate, 48000)
        if sample_rate != 48000:
            source = resample_poly(source, 48000 // divisor, sample_rate // divisor).astype(np.float32)
        with args.input.open('rb') as stream:
            report['input_sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
        report.update(input_file=str(args.input.resolve()), input_rate=sample_rate,
                      input_seconds=round(len(source) / 48000, 4),
                      input_rms=float(np.sqrt(np.mean(source ** 2))))
        attach_directory(args.models, [model for model in read_catalog() if model.free])
        started = time.perf_counter()
        kernel = load_kernel(dict(model_id=args.model, backend=args.backend, assets=str(args.assets),
                                  pitch=args.pitch, block_ms=args.block_ms,
                                  denoise_strength=.75 if args.legacy_quality else .5,
                                  quality_guard=not args.legacy_quality), channels=1)
        report['load_ms'] = round((time.perf_counter() - started) * 1000, 2)
        frames = kernel.block_frame
        for _ in range(2):
            validated_output(kernel, np.zeros((frames, 1), dtype=np.float32), 1)
        kernel.reset_stream()
        blocks, durations, stages = [], [], []
        padded = np.pad(source, (0, (-len(source)) % frames + 3 * frames))
        for offset in range(0, len(padded), frames):
            started = time.perf_counter()
            blocks.append(validated_output(kernel, padded[offset:offset + frames, None], 1).copy())
            durations.append((time.perf_counter() - started) * 1000)
            stages.append(dict(kernel.timings_ms))
        output = np.concatenate(blocks)[:, 0]
        rms = float(np.sqrt(np.mean(output ** 2)))
        if not np.isfinite(output).all() or rms < 1e-5:
            raise RuntimeError('Complete voice pipeline produced invalid or silent output')
        target = args.output_dir / 'converted.wav'
        sf.write(str(target), output, 48000, subtype='PCM_16')
        with target.open('rb') as stream:
            output_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        report.update(passed=True, pipeline=['RNNoise', 'HuBERT', 'RMVPE', 'RVC', 'SOLA'],
                      output_file=str(target.resolve()), output_sha256=output_sha, output_rms=rms,
                      output_peak=float(np.max(np.abs(output))),
                      clipped_sample_fraction=float(np.mean(np.abs(output) >= 1)),
                      output_seconds=round(len(output) / 48000, 4),
                      processed_blocks=len(blocks), block_ms_median=round(float(np.median(durations)), 2),
                      block_ms_p95=round(float(np.quantile(durations, .95)), 2),
                      over_budget_blocks=sum(ms > args.block_ms for ms in durations), stage_timings_ms=stages)
        joins = np.arange(frames, len(output), frames)
        jumps = np.abs(output[joins] - output[joins - 1])
        report.update(block_boundary_jump_max=float(jumps.max()), block_boundary_jump_median=float(np.median(jumps)),
                      output_guard_reduction_db=getattr(getattr(kernel, 'output_guard', None), 'reduction_db', 0.))
    except Exception as error:
        report.update(error_type=type(error).__name__, error=str(error))
    finally:
        if kernel is not None:
            for name in ('input_denoiser', 'output_denoiser'):
                denoiser = getattr(kernel, name, None)
                if denoiser is not None:
                    try:
                        denoiser.close()
                    except Exception as error:
                        report.update(passed=False, cleanup_error_type=type(error).__name__)
        (args.output_dir / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'stage_timings_ms'}, ensure_ascii=False))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
