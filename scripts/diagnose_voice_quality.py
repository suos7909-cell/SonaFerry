"""Measure local audio artifacts without playback, recording or uploads.

None of these measurements establishes perceptual naturalness, a real human
source, speaker identity or appropriate gender presentation.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy as np


def _db(value):
    return float(20 * np.log10(max(float(value), 1e-12)))


def analyze_aligned_envelopes(reference, output, rate, *, output_delay_samples=0):
    """Measure energy overfill/dropout against the kernel's aligned reference.

    Reference is already denoised/gated and SOLA aligned by the established
    kernel. The output guard's known delay is removed explicitly. These are
    acoustic observations, not labels for phonemes or natural speech.
    """
    source, generated = (np.asarray(x, dtype=np.float64) for x in (reference, output))
    if (source.ndim != 1 or source.shape != generated.shape or not len(source)
            or rate <= 0 or not np.isfinite(source).all() or not np.isfinite(generated).all()
            or type(output_delay_samples) is not int or not 0 <= output_delay_samples < len(source)):
        raise ValueError('Finite aligned mono audio and a bounded integer delay are required')
    if output_delay_samples:
        source, generated = source[:-output_delay_samples], generated[output_delay_samples:]
    hop = max(1, round(rate * .01))
    count = len(source) // hop
    if count < 2:
        raise ValueError('At least two ten-millisecond frames are required')
    a, b = (x[:count * hop].reshape(count, hop) for x in (source, generated))
    source_rms, output_rms = (np.sqrt(np.mean(x * x, axis=1)) for x in (a, b))
    active, quiet = source_rms >= .003, source_rms <= .001
    active_count, quiet_count = int(active.sum()), int(quiet.sum())
    def masked_rms(mask):
        return float(np.sqrt(np.mean(b[mask] ** 2))) if mask.any() else None
    quiet_rms, active_rms = masked_rms(quiet), masked_rms(active)
    correlation = None
    if active_count > 1:
        sa, sb = np.log(np.maximum(source_rms[active], 1e-12)), np.log(np.maximum(output_rms[active], 1e-12))
        if np.std(sa) > 1e-12 and np.std(sb) > 1e-12:
            correlation = float(np.corrcoef(sa, sb)[0, 1])
    return dict(frame_ms=hop / rate * 1000, active_reference_frames=active_count,
                quiet_reference_frames=quiet_count, output_delay_samples=output_delay_samples,
                active_reference_threshold_dbfs=_db(.003), quiet_reference_threshold_dbfs=_db(.001),
                output_rms_on_quiet_reference_dbfs=_db(quiet_rms) if quiet_rms is not None else None,
                output_rms_on_active_reference_dbfs=_db(active_rms) if active_rms is not None else None,
                quiet_to_active_output_db=(_db(quiet_rms) - _db(active_rms)
                    if quiet_rms is not None and active_rms is not None else None),
                output_silent_fraction_on_active_reference=(float(np.mean(output_rms[active] <= .001))
                    if active_count else None), active_envelope_correlation=correlation,
                listening_review_completed=False, perceptual_quality='not assessed')


def analyze_samples(samples, rate, *, block_seconds=.4):
    source = np.asarray(samples, dtype=np.float64)
    if source.ndim == 1:
        source = source[:, None]
    if source.ndim != 2 or not len(source) or rate <= 0 or not np.isfinite(source).all():
        raise ValueError("Finite nonempty sample matrix and positive sample rate required")
    mono = source.mean(axis=1)
    stereo_rms = np.sqrt(np.mean(source ** 2))
    rms = np.sqrt(np.mean(mono ** 2))
    peak = np.max(np.abs(source))
    block = max(1, round(rate * block_seconds))
    points = np.arange(block, len(mono) - 1, block)
    delta = np.abs(np.diff(mono))
    jumps = delta[points - 1]
    controls = []
    for shift in (-.03, -.02, -.01, .01, .02, .03):
        offset = points + round(rate * shift)
        offset = offset[(offset > 0) & (offset < len(mono))]
        controls.extend(delta[offset - 1])
    boundary_p95 = float(np.quantile(jumps, .95)) if len(jumps) else 0
    control_p95 = float(np.quantile(controls, .95)) if len(controls) else 0
    window = max(1, round(rate * .01))
    steps = []
    for point in points:
        before = np.sqrt(np.mean(mono[max(0, point - window):point] ** 2))
        after = np.sqrt(np.mean(mono[point:min(len(mono), point + window)] ** 2))
        if max(before, after) > .003:
            steps.append(abs(_db(after) - _db(before)))
    return dict(seconds=len(mono) / rate, rate=rate, channels=source.shape[1],
                peak=float(peak), peak_dbfs=round(_db(peak), 3), rms_dbfs=round(_db(rms), 3),
                crest_db=round(_db(peak) - _db(rms), 3),
                hard_clip_fraction=float(np.mean(np.abs(source) >= 32767 / 32768)),
                near_full_scale_fraction=float(np.mean(np.abs(source) >= .98)),
                dc_offset=float(mono.mean()),
                stereo_downmix_loss_db=round(max(0, _db(stereo_rms) - _db(rms)), 3),
                block_seconds=block_seconds, boundary_count=len(points),
                boundary_jump_p95=boundary_p95, control_jump_p95=control_p95,
                boundary_jump_to_control_p95=boundary_p95 / max(control_p95, 1e-12),
                boundary_rms_step_db_p95=float(np.quantile(steps, .95)) if steps else 0,
                derivative_p99=float(np.quantile(delta, .99)) if len(delta) else 0,
                finite=True, listening_review_completed=False,
                perceptual_quality="not assessed")


def scan(root):
    import soundfile as sf
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from prepare_voice_assets import analyze_wav

    rows = []
    for path in sorted((root / "data/previews").glob("*.wav")):
        source, rate = sf.read(path, dtype="float64", always_2d=True)
        metrics = analyze_samples(source, rate)
        acoustic, _ = analyze_wav(path)
        metrics.update(file=path.name, group="synthetic_conversion" if path.name.endswith("-local-review.wav") else "retained_original",
                       median_f0_hz=acoustic["median_f0_hz"],
                       periodic_frames=acoustic["estimated_periodic_frames"], active_frames=acoustic["active_frames"],
                       spectral_centroid_hz=acoustic["median_spectral_centroid_hz"])
        rows.append(metrics)
    reference_path = root / "docs/voice-inventory-reference.wav"
    reference_acoustic, _ = analyze_wav(reference_path)
    groups = {}
    for name in ("retained_original", "synthetic_conversion"):
        group = [row for row in rows if row["group"] == name]
        groups[name] = dict(count=len(group), hard_clipped_files=sum(row["hard_clip_fraction"] > 0 for row in group),
                            files_above_98_percent_peak=sum(row["peak"] >= .98 for row in group),
                            median_boundary_jump_ratio=float(np.median([row["boundary_jump_to_control_p95"] for row in group])),
                            max_boundary_jump_ratio=max(row["boundary_jump_to_control_p95"] for row in group),
                            median_boundary_rms_step_db=float(np.median([row["boundary_rms_step_db_p95"] for row in group])),
                            f0_p10_p50_p90_hz=[float(value) for value in np.quantile([row["median_f0_hz"] for row in group if row["median_f0_hz"]], [.1, .5, .9])],
                            all_mono=all(row["channels"] == 1 for row in group))
    report = dict(schema_version=1, listening_review_completed=False, reference=reference_acoustic,
                  notes=["A boundary ratio above one is not by itself an audible click; compare against matched phase controls and inspect individually.",
                         "Clipping, stereo cancellation and block seams are only several possible causes of poor sound.",
                         "No retained original clip has verified human-recording provenance in this repository.",
                         "The original DSP/defaults are unchanged from the frontend backup; the newly substituted audition input and configuration changed."],
                  groups=groups, files=rows)
    output = root / "docs/audio-quality-diagnosis.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(dict(groups=groups, sapi_reference_median_f0_hz=reference_acoustic["median_f0_hz"]), ensure_ascii=False, indent=2))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    scan(args.root.resolve())
