"""Render missing auditions locally through the existing SonaFerry engine.

No microphones, speakers, virtual devices or network services are opened. This
creates synthetic-reference conversions for review, not verified recordings of
the original speaker. It does not assert redistribution rights in any model or
in Windows' installed TTS voice. Existing audio files are never overwritten.
This renderer never attaches unlistened output to the product catalog.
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
import subprocess
import sys
import time
from types import SimpleNamespace

REFERENCE_TEXT = "你好，欢迎使用本地声音工作台。现在测试清晰的语音，轻声和正常说话。"
SETTINGS = dict(pitch=0, formant=0, index_rate=0, rms_mix_rate=1,
                block_time=.4, crossfade_time=.04, extra_time=.5,
                threhold=-60, I_noise_reduce=False, O_noise_reduce=False,
                denoise_strength=.75, f0method="rmvpe", noise_rack=None,
                quality_alignment=True, content_profile=None, tail_protection=False)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def synthesize_reference(path):
    if os.name != "nt":
        raise RuntimeError("SAPI reference synthesis requires Windows; supply --input instead")
    quoted_path = str(path).replace("'", "''")
    quoted_text = REFERENCE_TEXT.replace("'", "''")
    script = f"""$ErrorActionPreference='Stop'
$voice=New-Object -ComObject SAPI.SpVoice
$token=$voice.GetVoices() | Where-Object {{$_.GetDescription() -like '*Huihui*'}} | Select-Object -First 1
if ($null -eq $token) {{throw 'Microsoft Huihui Desktop Chinese voice is not installed'}}
$voice.Voice=$token
$voice.Rate=0
$stream=New-Object -ComObject SAPI.SpFileStream
$stream.Format.Type=22
$stream.Open('{quoted_path}',3,$false)
$voice.AudioOutputStream=$stream
[void]$voice.Speak('{quoted_text}')
$stream.Close()
[void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($voice)
[void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($stream)
"""
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], check=True, timeout=60)


def reference_provenance(path, root, duration, *, synthetic=False):
    return dict(file=str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
                sha256=digest(path), seconds=duration,
                source="Windows SAPI offline synthesis" if synthetic else "User-supplied local WAV",
                voice="Microsoft Huihui Desktop - Chinese (Simplified)" if synthetic else "",
                text=REFERENCE_TEXT if synthetic else "", rate=0 if synthetic else None,
                recording=False if synthetic else None,
                license="Not asserted; local review reference, do not infer redistribution rights")


def select_preview_models(models, limit, *, include_existing=False):
    return [model for model in models if not model.preview or
            (include_existing and model.preview != model.id + "-local-review.wav")][:limit]


def validate_reference_report(reference, previous, *, synthetic_requested=False, created=False):
    recorded = previous.get("reference", {})
    same_reference = reference["sha256"] == recorded.get("sha256")
    if previous.get("rows") and not same_reference:
        raise ValueError("Reference differs from the existing generation report; preserve that report and use a separate output workflow")
    if synthetic_requested and not created and not (same_reference and recorded.get("source") == "Windows SAPI offline synthesis"):
        raise ValueError("Existing default reference has no matching SAPI provenance; supply it explicitly with --input")


def generate(root, input_path, limit, attach, *, synthetic_reference=False, include_existing=False):
    if attach:
        raise ValueError("无法自动加入产品音色库：生成试听尚未经过人工听辨确认。请移除 --attach，仅生成待复核文件；产品试听须单独审核后维护。")
    sys.path[:0] = [str(root / "src"), str(root / "engine")]
    os.environ.update(VOICE_STUDIO_ASSETS=str(root / "assets"), HF_HUB_OFFLINE="1",
                      TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", RVC_CUDA_GRAPH="0",
                      OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="2")
    import numpy as np
    import soundfile as sf
    import torch
    from scipy.signal import resample_poly
    from voice_studio.worker import prepare_engine
    from voice_studio.domain import read_catalog
    from voice_studio.model_store import resolve_models, verify_model
    from voice_studio.compat_offline import RESOURCE_FILES

    data = root / "data"
    report_path = root / "docs/voice-inventory-generated-previews.json"
    for relative, size, checksum in RESOURCE_FILES:
        if relative.startswith("assets/"):
            asset = root / relative
            if asset.stat().st_size != size or digest(asset) != checksum:
                raise ValueError("Pinned offline engine resource does not match: " + relative)
    created_reference = False
    if not input_path.is_file():
        if not synthetic_reference:
            raise FileNotFoundError("Supplied reference WAV does not exist: " + str(input_path))
        synthesize_reference(input_path)
        created_reference = True
    source, rate = sf.read(input_path, dtype="float32", always_2d=True)
    if not 8000 <= rate <= 96000 or not 1 <= source.shape[1] <= 8 or not 1 <= len(source) / rate <= 30:
        raise ValueError("Reference must be a 1–30 second local WAV with supported sample rate/channels")
    source = source.mean(axis=1)
    if not np.isfinite(source).all() or np.max(np.abs(source)) > 1:
        raise ValueError("Reference must contain finite normalized audio")
    divisor = math.gcd(rate, 48000)
    source = resample_poly(source, 48000 // divisor, rate // divisor).astype(np.float32)
    reference = reference_provenance(input_path, root, len(source) / 48000, synthetic=synthetic_reference)
    previous = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else {}
    validate_reference_report(reference, previous, synthetic_requested=synthetic_reference, created=created_reference)
    report = dict(schema_version=1, reference=reference, engine="Existing voice_studio.worker.prepare_engine / RealtimeKernel",
                  settings=SETTINGS, backend="CPU", torch=torch.__version__, threads=2,
                  seed=0, audio_devices_opened=False, network=False,
                  listening_review_completed=False, rows=[])
    if previous.get("reference", {}).get("sha256") == reference["sha256"]:
        report["rows"] = previous.get("rows", [])
    catalog_path = data / "catalog.json"
    models = select_preview_models(resolve_models(read_catalog(catalog_path)), limit, include_existing=include_existing)
    Kernel = prepare_engine(root / "assets")
    torch.set_num_threads(2)
    torch.set_flush_denormal(True)
    kernel = Kernel()
    try:
        for model in models:
            started = time.perf_counter()
            row = dict(id=model.id, sha256=model.sha256, status="started", listening_review_completed=False,
                       previous_catalog_preview=model.preview, original_preview_action="Retained unchanged")
            output_name = model.id + "-local-review.wav"
            output = data / "previews" / output_name
            try:
                if output.exists():
                    raise FileExistsError("Output already exists; existing audio is never overwritten: " + output_name)
                verify_model(model)
                torch.manual_seed(0)
                kernel.config = SimpleNamespace(device=torch.device("cpu"), is_half=False,
                                                directml_cpu_pitch=True, pitch_protection="off")
                kernel.gui_config = SimpleNamespace(pth_path=model.weights, index_path="", **SETTINGS)
                kernel.function = "vc"
                kernel.get_device_samplerate = lambda: 48000
                kernel.get_device_channels = lambda: 2
                # Established engine owns all checkpoint loading (weights_only=True).
                with contextlib.redirect_stdout(io.StringIO()):
                    kernel.setup()
                    padded = np.pad(source, (0, (-len(source)) % kernel.block_frame + kernel.block_frame * 2))
                    rendered = [kernel.process(padded[offset:offset + kernel.block_frame, None])[:, 0].copy()
                                for offset in range(0, len(padded), kernel.block_frame)]
                audio = np.concatenate(rendered)
                if not np.isfinite(audio).all() or np.max(np.abs(audio)) <= 1e-6:
                    raise ValueError("Inference returned non-finite or silent audio")
                peak = float(np.max(np.abs(audio)))
                gain = min(1, .97 / peak)
                sf.write(output, audio * gain, 48000, subtype="PCM_16")
                row.update(status="rendered", preview=output_name, output_sha256=digest(output),
                           duration_seconds=len(audio) / 48000, peak_before_gain=peak,
                           applied_gain=gain, finite=True, sample_rate=48000,
                           checkpoint_version=kernel.rvc.version, checkpoint_sample_rate=kernel.rvc.tgt_sr,
                           checkpoint_correspondence_verified=True,
                           wall_seconds=round(time.perf_counter() - started, 3))
            except Exception as error:
                row.update(status="failed", error_type=type(error).__name__, error=str(error),
                           wall_seconds=round(time.perf_counter() - started, 3))
            report["rows"] = [item for item in report["rows"] if item["id"] != model.id] + [row]
            write_json(report_path, report)
            print(json.dumps(row, ensure_ascii=False), flush=True)
            gc.collect()
    finally:
        for name in ("input_denoiser", "output_denoiser"):
            denoiser = getattr(kernel, name, None)
            if denoiser:
                denoiser.close()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--input", type=Path, help="Local permitted reference WAV; never uploaded")
    parser.add_argument("--limit", type=int, default=45, choices=range(1, 66))
    parser.add_argument("--attach", action="store_true", help="Refused: unlistened generated output cannot be attached as a product audition")
    parser.add_argument("--include-existing", action="store_true", help="Also standardize legacy auditions; retain their original files and skip completed local conversions")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    root = args.root.resolve()
    try:
        report = generate(root, args.input.resolve() if args.input else root / "docs/voice-inventory-reference.wav",
                          args.limit, args.attach, synthetic_reference=args.input is None, include_existing=args.include_existing)
    except ValueError as error:
        parser.exit(2, "Error: " + str(error) + "\n")
    raise SystemExit(1 if any(row["status"] == "failed" for row in report["rows"]) else 0)
