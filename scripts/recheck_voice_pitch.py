"""Independent CPU YIN check of four already-rendered default cases.

No rendering, device use, playback, uploads or product changes. The estimator
can still make harmonic errors; its agreement is not a naturalness score.
"""
import json
import os
from pathlib import Path

os.environ.update(OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1')


def main():
    import librosa
    import numpy as np
    import soundfile as sf
    from scipy.ndimage import binary_erosion
    from scipy.signal import resample_poly

    root = Path(__file__).resolve().parents[1]
    audit = root / 'docs/verification/all-voices-cuda13'
    report = json.loads((audit / 'report.json').read_text(encoding='utf-8'))
    selected = [('free_male', 'male_reference'), ('free_male', 'cross_register_down12'),
                ('rvc_1e06a35d8669464f72e4', 'male_reference'),
                ('rvc_1e06a35d8669464f72e4', 'cross_register_up12')]
    output = dict(method='librosa.yin', sample_rate=16000, frame_length=1024,
        hop_samples=160, fmin=60, fmax=600, output_guard_delay_removed_ms=5,
        mask='supplied nonzero RMVPE F0, voiced-run edges eroded by 30 ms, output RMS >=.003',
        listening_review_completed=False, subjective_naturalness_certified=False,
        warning='Different estimators/windows can disagree; these are not listening or naturalness scores', cases=[])
    for model_id, label in selected:
        row = next(x for x in report['cases'] if x['model_id'] == model_id and x['case'] == label)
        audio, rate = sf.read(root / row['output'], dtype='float32')
        if rate != 48000:
            raise ValueError('Expected known 48 kHz audit output')
        audio = resample_poly(audio[240:], 1, 3)
        yin = librosa.yin(audio, fmin=60, fmax=600, sr=16000, frame_length=1024,
                          hop_length=160, center=True)
        supplied = np.asarray(row['actual_rmvpe_f0']['frames'])
        n = min(len(yin), len(supplied), len(audio) // 160)
        rms = np.sqrt(np.mean(audio[:n * 160].reshape(n, 160) ** 2, axis=1))
        mask = binary_erosion(supplied[:n] > 0, structure=np.ones(7)) & (rms >= .003)
        if mask.sum() < 20:
            raise ValueError('Insufficient stable voiced frames for pitch recheck')
        cents = 1200 * np.log2(yin[:n][mask] / supplied[:n][mask])
        item = dict(model_id=model_id, case=label, pitch_semitones=row['pitch_semitones'],
            stable_voiced_frames=int(mask.sum()),
            supplied_f0_p10_p50_p90_hz=np.percentile(supplied[:n][mask], [10, 50, 90]).tolist(),
            yin_p10_p50_p90_hz=np.percentile(yin[:n][mask], [10, 50, 90]).tolist(),
            median_absolute_difference_cents=float(np.median(np.abs(cents))),
            fraction_within_150_cents=float(np.mean(np.abs(cents) <= 150)),
            fraction_near_octave_difference=float(np.mean(np.abs(np.abs(cents) - 1200) <= 150)),
            initial_windowed_autocorrelation_median_hz=row['output_acoustic']['median_f0_hz'])
        output['cases'].append(item)
    (audit / 'pitch-recheck.json').write_text(json.dumps(output, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
