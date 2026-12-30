"""Two isolated direction comparisons; never attach results to the catalog.

Inputs are retained local speech clips whose human-recording provenance is
unknown. Outputs need listening review and are not approved voice auditions.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace


def main(root):
    sys.path[:0] = [str(root / "src"), str(root / "engine"), str(root / "scripts")]
    os.environ.update(VOICE_STUDIO_ASSETS=str(root / "assets"), HF_HUB_OFFLINE="1",
                      TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", RVC_CUDA_GRAPH="0",
                      OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2")
    import numpy as np
    import soundfile as sf
    import torch
    from scipy.signal import resample_poly
    from voice_studio.domain import read_catalog, content_profile, NUOMI_ID
    from voice_studio.model_store import resolve_models, verify_model
    from voice_studio.worker import prepare_engine
    from voice_studio.stream_recovery import StreamRecovery
    from voice_studio.voice_quality import OutputLevelProcessor
    from prepare_voice_assets import analyze_wav
    from diagnose_voice_quality import analyze_samples

    output_root = root / "docs/audio-quality-comparison"
    output_root.mkdir(exist_ok=True)
    models = {model.id: model for model in resolve_models(read_catalog(root / "data/catalog.json"))}
    cases = [("lower_reference_up12", "free_male-preview4.wav", NUOMI_ID, 12),
             ("higher_reference_down12", "free_female-preview4.wav", "free_male", -12)]
    report = dict(schema_version=1, scope="Two bounded local comparisons, not catalog previews",
                  listening_review_completed=False, audio_devices_opened=False, network=False,
                  input_provenance="Retained speech clips; human recording and original speaker not verified",
                  cases=[])
    Kernel = prepare_engine(root / "assets")
    torch.set_num_threads(2)
    torch.set_flush_denormal(True)
    kernel = Kernel()
    try:
        for label, filename, model_id, pitch in cases:
            started = time.perf_counter()
            source_path, model = root / "data/previews" / filename, models[model_id]
            output_path = output_root / (label + ".wav")
            if output_path.exists():
                raise FileExistsError("Do not overwrite a comparison recording: " + str(output_path))
            verify_model(model)
            source, rate = sf.read(source_path, dtype="float32", always_2d=True)
            source = source.mean(axis=1)
            if not 1 <= len(source) / rate <= 15:
                raise ValueError("Bounded comparison expects a 1–15 second input")
            divisor = math.gcd(rate, 48000)
            source = resample_poly(source, 48000 // divisor, rate // divisor).astype(np.float32)
            torch.manual_seed(0)
            settings = dict(pth_path=model.weights, index_path="", pitch=pitch, formant=0,
                            index_rate=0, rms_mix_rate=1, block_time=.2, crossfade_time=.04,
                            extra_time=1.5, threhold=-60, I_noise_reduce=False, O_noise_reduce=False,
                            denoise_strength=.75, f0method="rmvpe", noise_rack=None,
                            quality_alignment=True, content_profile=content_profile(model.sha256),
                            tail_protection=False)
            kernel.config = SimpleNamespace(device=torch.device("cpu"), is_half=False,
                                            directml_cpu_pitch=True, pitch_protection="off")
            kernel.gui_config = SimpleNamespace(**settings)
            kernel.function = "vc"
            kernel.get_device_samplerate = lambda: 48000
            kernel.get_device_channels = lambda: 2
            with contextlib.redirect_stdout(io.StringIO()):
                kernel.setup()
                recovery = StreamRecovery(kernel, 2)
                levels = OutputLevelProcessor()
                padded = np.pad(source, (0, (-len(source)) % kernel.block_frame + 2 * kernel.block_frame))
                output = []
                similarities, gains = [], []
                for offset in range(0, len(padded), kernel.block_frame):
                    data = padded[offset:offset + kernel.block_frame, None]
                    # Kernel handles SOLA/crossfade. Recovery and output levels
                    # match the existing live worker rather than bypassing it.
                    converted = levels.process(recovery.process(data, sample_position=offset), input_audio=data)
                    output.append(converted[:, 0].copy())
                    similarities.append(kernel.sola_similarity)
                    gains.append(kernel.content_gain)
            audio = np.concatenate(output)
            if not np.isfinite(audio).all():
                raise ValueError("Non-finite comparison result")
            sf.write(output_path, audio, 48000, subtype="PCM_16")
            source_acoustic, _ = analyze_wav(source_path)
            output_acoustic, _ = analyze_wav(output_path)
            row = dict(case=label, input=filename, input_sha256=hashlib.sha256(source_path.read_bytes()).hexdigest(),
                       model_id=model.id, checkpoint_sha256=model.sha256, output=str(output_path.relative_to(root)),
                       output_sha256=hashlib.sha256(output_path.read_bytes()).hexdigest(),
                       pitch_semitones=pitch, expected_f0_multiplier=2 ** (pitch / 12),
                       settings={key: value for key, value in settings.items() if key != "pth_path"},
                       input_acoustic=source_acoustic, output_acoustic=output_acoustic,
                       output_artifacts=analyze_samples(audio, 48000, block_seconds=.2),
                       sola_similarity_min=min(value for value in similarities if value is not None),
                       content_gain_min=min(gains), recovery=recovery.snapshot(), output_levels=levels.snapshot(),
                       wall_seconds=round(time.perf_counter() - started, 3), listening_review_completed=False)
            report["cases"].append(row)
            (output_root / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps({key: row[key] for key in ("case", "output", "pitch_semitones", "wall_seconds")}
                             | dict(input_f0=source_acoustic["median_f0_hz"], output_f0=output_acoustic["median_f0_hz"])), flush=True)
    finally:
        for name in ("input_denoiser", "output_denoiser"):
            processor = getattr(kernel, name, None)
            if processor:
                processor.close()
    return report


if __name__ == "__main__":
    main(Path(__file__).resolve().parents[1])
