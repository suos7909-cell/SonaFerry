"""Eight bounded CUDA quality-policy checks using retained local speech.

No audio devices, network, SAPI, catalog updates or product audition writes.
The output is diagnostic material and has not passed a listening review.
"""
from __future__ import annotations

import argparse
import contextlib
import gc
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace


def main(root: Path):
    sys.path[:0] = [str(root / "src"), str(root / "engine"), str(root / "scripts")]
    os.environ.update(VOICE_STUDIO_ASSETS=str(root / "assets"), HF_HUB_OFFLINE="1",
                      TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1",
                      RVC_CUDA_GRAPH="0", OPENBLAS_NUM_THREADS="1",
                      OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    import numpy as np
    import soundfile as sf
    import torch
    from scipy.signal import resample_poly
    from voice_studio.domain import AudioSettings, NUOMI_ID, content_profile, read_catalog
    from voice_studio.model_store import resolve_models, verify_model
    from voice_studio.worker import (prepare_engine, configure_inference_precision,
                                     cuda_precision_snapshot)
    from voice_studio.stream_recovery import StreamRecovery
    from voice_studio.voice_quality import OutputLevelProcessor
    from voice_studio.acceleration_evidence import module_placement
    from prepare_voice_assets import analyze_wav
    from diagnose_voice_quality import analyze_samples

    if not torch.cuda.is_available():
        raise RuntimeError("This comparison requires verified local CUDA; CPU fallback is forbidden")
    device = torch.device("cuda:0")
    proof = torch.tensor([1., 2., 3.], device=device).square().cpu()
    if not torch.isfinite(proof).all() or not torch.equal(proof, torch.tensor([1., 4., 9.])):
        raise RuntimeError("CUDA tensor readback did not match the expected finite values")
    output_root = root / "docs/verification/gpu-quality-offline"
    if output_root.exists():
        raise FileExistsError("Refusing to overwrite a quality comparison: " + str(output_root))
    models = {m.id: m for m in resolve_models(read_catalog(root / "data/catalog.json"))}
    inputs = [("free_male", "free_male-preview4.wav"),
              (NUOMI_ID, "free_female-preview4.wav")]
    for model_id, filename in inputs:
        verify_model(models[model_id])
        if not (root / "data/previews" / filename).is_file():
            raise FileNotFoundError(filename)
    profiles = [("h05-f16", .5, "float16"), ("h15-f16", 1.5, "float16"),
                ("h25-f16", 2.5, "float16"), ("h15-f32", 1.5, "float32")]
    output_root.mkdir(parents=True)
    report_path = output_root / "report.json"
    report = dict(
        schema_version=1, status="running", expected_cases=8,
        audio_devices_opened=False, network_used=False, sapi_used=False,
        original_assets_modified=False, approved_for_product_audition=False,
        listening_review_completed=False,
        input_provenance="Retained local speech; human recording and speaker provenance unknown",
        limitations=["Artifact statistics are not naturalness or intelligibility scores.",
                     "Offline completed block timings do not measure physical end-to-end latency.",
                     "This bounded matrix does not certify sustained realtime speech performance."],
        runtime=dict(torch=torch.__version__, torchaudio=__import__("torchaudio").__version__,
                     torch_cuda=torch.version.cuda, device=str(device),
                     device_name=torch.cuda.get_device_name(0),
                     device_memory_bytes=torch.cuda.get_device_properties(0).total_memory,
                     cuda_readback=proof.tolist(),
                     nvidia_tf32_override=os.environ.get("NVIDIA_TF32_OVERRIDE")),
        cases=[],
    )

    def save():
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")

    def summarize(values):
        return dict(samples=len(values), p50_ms=float(np.percentile(values, 50)),
                    p95_ms=float(np.percentile(values, 95)),
                    p99_ms=float(np.percentile(values, 99)), max_ms=max(values))

    save()
    Kernel = prepare_engine(root / "assets")
    torch.set_num_threads(1)
    torch.set_flush_denormal(True)
    # Hold FP32 arithmetic controls constant for all profiles, so context and
    # parameter dtype are the only intentional variables in this matrix.
    configure_inference_precision(torch, device, torch.float16, "float32")
    for model_id, filename in inputs:
        model, source_path = models[model_id], root / "data/previews" / filename
        source, rate = sf.read(source_path, dtype="float32", always_2d=True)
        source = source.mean(axis=1)
        if not 1 <= len(source) / rate <= 15:
            raise ValueError("Comparison input must be bounded to 1–15 seconds")
        divisor = math.gcd(rate, 48000)
        source = resample_poly(source, 48000 // divisor, rate // divisor).astype(np.float32)
        input_acoustic, _ = analyze_wav(source_path)
        for profile, context, precision in profiles:
            started = time.perf_counter()
            label = model_id + "-" + profile
            kernel = None
            recovery = levels = None
            row = dict(case=label, status="running", model_id=model_id,
                       checkpoint_sha256=model.sha256, input=filename,
                       input_sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
                       input_acoustic=input_acoustic, listening_review_completed=False,
                       approved_for_product_audition=False)
            report["cases"].append(row)
            save()
            try:
                dtype, precision_policy = configure_inference_precision(
                    torch, device, torch.float16, precision)
                settings = AudioSettings(pitch=0, formant=0, index_rate=0,
                    rms_mix_rate=1, output_gain_db=0, block_time=.2,
                    crossfade_time=.04, extra_time=context, threshold=-55,
                    input_denoise=True, output_denoise=False, denoise_strength=.75,
                    pitch_protection="off", tail_protection=True, f0method="rmvpe",
                    model_id=model_id, component="cuda13", device_index=0,
                    inference_precision=precision)
                torch.manual_seed(0)
                torch.cuda.manual_seed_all(0)
                kernel = Kernel()  # A fresh model instance for every dtype/profile.
                kernel.config = SimpleNamespace(device=device, is_half=dtype == torch.float16,
                    directml_cpu_pitch=False, pitch_protection=settings.pitch_protection)
                kernel.gui_config = SimpleNamespace(pth_path=model.weights, index_path="",
                    pitch=settings.pitch, formant=settings.formant, index_rate=0,
                    rms_mix_rate=settings.rms_mix_rate, block_time=settings.block_time,
                    crossfade_time=settings.crossfade_time, extra_time=settings.extra_time,
                    threhold=settings.threshold, I_noise_reduce=settings.input_denoise,
                    O_noise_reduce=settings.output_denoise,
                    denoise_strength=settings.denoise_strength, f0method=settings.f0method,
                    noise_rack=None, quality_alignment=True,
                    content_profile=content_profile(model.sha256),
                    tail_protection=settings.tail_protection)
                kernel.function = "vc"
                kernel.get_device_samplerate = lambda: 48000
                kernel.get_device_channels = lambda: 2
                with contextlib.redirect_stdout(io.StringIO()):
                    kernel.setup()
                    padded = np.pad(source, (0, (-len(source)) % kernel.block_frame
                                            + 2 * kernel.block_frame))
                    # Warm actual retained source chunks, not synthetic auditions.
                    for index in range(8):
                        start = index * kernel.block_frame
                        kernel.process(padded[start:start + kernel.block_frame, None])
                    kernel.reset_stream()
                    kernel.execution_evidence.begin_live()
                    torch.manual_seed(0)
                    torch.cuda.manual_seed_all(0)
                    torch.cuda.reset_peak_memory_stats(device)
                    recovery = StreamRecovery(kernel, 2)
                    levels = OutputLevelProcessor()
                    timings, output, similarities, gains, stages = [], [], [], [], []
                    for offset in range(0, len(padded), kernel.block_frame):
                        data = padded[offset:offset + kernel.block_frame, None]
                        block_started = time.perf_counter()
                        converted = levels.process(
                            recovery.process(data, sample_position=offset), input_audio=data)
                        # Host readback and the existing output guard completed.
                        timings.append((time.perf_counter() - block_started) * 1000)
                        if not np.isfinite(converted).all():
                            raise ValueError("Non-finite converted output")
                        output.append(converted[:, 0].copy())
                        similarities.append(kernel.sola_similarity)
                        gains.append(kernel.content_gain)
                        stages.append(dict(kernel.timings_ms))
                audio = np.concatenate(output)
                output_path = output_root / (label + ".wav")
                sf.write(output_path, audio, 48000, subtype="PCM_16")
                output_acoustic, _ = analyze_wav(output_path)
                execution = kernel.execution_evidence.snapshot()
                rmvpe = module_placement(kernel.rvc.model_rmvpe.model)
                expected_dtype = precision
                for placement in [*execution["models"].values(), rmvpe]:
                    if placement["devices"] != ["cuda:0"] or placement["dtypes"] != [expected_dtype]:
                        raise RuntimeError("Actual network placement/dtype did not match this profile")
                if not execution["model_tensor_path_verified"]:
                    raise RuntimeError("Completed model tensor path was not verified")
                actual_cuda_math = cuda_precision_snapshot(torch)
                if precision == "float32" and not actual_cuda_math["tf32_disabled"]:
                    raise RuntimeError("FP32 profile unexpectedly allowed TF32 after rendering")
                row.update(status="complete", output=str(output_path.relative_to(root)),
                    output_sha256=hashlib.sha256(output_path.read_bytes()).hexdigest(),
                    settings=dict(pitch=0, formant=0, index_rate=0, rms_mix_rate=1,
                        block_time=.2, crossfade_time=.04, extra_time=context,
                        inference_precision=precision, f0method="rmvpe", input_denoise=True,
                        output_denoise=False, threshold=-55, tail_protection=True),
                    precision_policy=precision_policy, actual_cuda_math=actual_cuda_math,
                    execution=execution,
                    rmvpe_parameters=rmvpe, rmvpe_is_half=kernel.rvc.model_rmvpe.is_half,
                    articulation_enabled=kernel.articulation is not None,
                    content_profile=content_profile(model.sha256), content_gain_min=min(gains),
                    output_acoustic=output_acoustic,
                    output_artifacts=analyze_samples(audio, 48000, block_seconds=.2),
                    completed_block_timings_ms=timings, completed_timing_summary=summarize(timings),
                    rvc_stage_host_ms=dict(kernel.rvc.timings_ms), kernel_stage_timings_ms=stages,
                    sola_similarity_min=min(x for x in similarities if x is not None),
                    recovery=recovery.snapshot(), output_levels=levels.snapshot(),
                    peak_cuda_allocated_bytes=torch.cuda.max_memory_allocated(device),
                    wall_seconds=round(time.perf_counter() - started, 3))
                if row["recovery"]["invalid_render_blocks"]:
                    row["status"] = "failed_invalid_render"
            except Exception as error:
                row.update(status="failed", error_type=type(error).__name__, error=str(error),
                           wall_seconds=round(time.perf_counter() - started, 3))
            finally:
                if kernel is not None:
                    for name in ("input_denoiser", "output_denoiser"):
                        processor = getattr(kernel, name, None)
                        if processor is not None:
                            processor.close()
                recovery = levels = None
                del kernel
                gc.collect()
                torch.cuda.empty_cache()
                save()
                print(json.dumps({key: row.get(key) for key in
                    ("case", "status", "wall_seconds", "completed_timing_summary", "error")}),
                    flush=True)
    report["status"] = ("complete" if len(report["cases"]) == 8
                         and all(x["status"] == "complete" for x in report["cases"]) else "failed")
    save()
    return report["status"] == "complete"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-cuda-comparison", action="store_true",
                        help="Run exactly the eight offline cases and save unreviewed diagnostics")
    args = parser.parse_args()
    if not args.run_cuda_comparison:
        parser.error("Pass --run-cuda-comparison to run the bounded offline matrix")
    raise SystemExit(0 if main(Path(__file__).resolve().parents[1]) else 1)
