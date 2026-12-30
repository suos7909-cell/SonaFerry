"""Compare local one- and two-reading filters on held-out speech.

All features live in memory. No microphone, stored profile, model downloads,
device changes or audio exports. Use independent clips of the same speaker.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import numpy as np
import soundfile as sf
import soxr
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio.speaker_enroll_entry import SECONDS, enroll_audio
from voice_studio.speaker_focus import create_focus, deserialize, load_models


def read(path, amplitude=.035):
    raw, rate = sf.read(path, dtype='float32', always_2d=True)
    audio = raw.mean(axis=1)
    if rate != 16000:
        audio = soxr.resample(audio, rate, 16000)
    if len(audio) < 1600 or not np.isfinite(audio).all() or np.std(audio) < 1.e-5:
        raise ValueError('请使用清晰、有效的语音文件。')
    audio -= np.mean(audio)
    return audio * np.float32(amplitude / np.std(audio))


def enroll(paths, models):
    recording = np.concatenate([read(path) for path in paths])
    length = SECONDS * 16000
    if len(recording) < length:
        raise ValueError(f'每种说法至少需要 {SECONDS} 秒录入材料。')
    return deserialize(enroll_audio(soxr.resample(recording[:length], 16000, 48000), *models))


def scenes(mandarin, dialect, guest):
    yield 'mandarin', mandarin, mandarin
    yield 'dialect', dialect, dialect
    yield 'soft_dialect', dialect * .058, dialect * .058
    if guest is not None:
        n = min(len(dialect), len(guest))
        yield 'other', guest[:n], guest[:n]
        yield 'overlap', dialect[:n] + guest[:n], dialect[:n]


def evaluate(processor, clips, hop):
    segments = []
    start = 9600
    pause = np.zeros(start, 'f')
    audio = [pause]
    for label, samples, source in clips:
        audio.extend((samples, pause))
        segments.append((label, slice(start, start+len(samples)), source))
        start += len(samples) + len(pause)
    x = np.concatenate(audio)
    delay = processor.lookahead + processor.separator.delay
    padded = np.pad(x, (0, delay + (-(len(x)+delay)) % hop))
    output, masks = [], []
    for block in padded.reshape(-1, hop):
        separated = processor.process16(block)
        output.append(separated * processor.mask if processor.mode == 'continuous' else separated)
        masks.append(processor.mask.copy())
    y = np.concatenate(output)[delay:delay+len(x)]
    gains = np.concatenate(masks)[delay:delay+len(x)]
    if len(y) != len(x) or not np.isfinite(y).all():
        raise RuntimeError('变声前的过滤输出异常。')

    def frames(v):
        return v[:len(v)//160*160].reshape(-1, 160)

    result = {}
    for name, section, ref in segments:
        active = np.std(frames(ref), axis=1) > max(.00015, np.std(ref) * .09)
        reduced = active & (frames(gains[section]).mean(axis=1) < .30)
        lengths = np.diff(np.flatnonzero(~np.r_[False, reduced, False])) - 1
        stats = dict(active_frames=int(active.sum()), reduced_frames=int(reduced.sum()),
                     events_80ms=int((lengths >= 8).sum()))
        if name == 'other':
            stats['level_change_db'] = round(float(20*np.log10(max(1.e-6, np.std(y[section])/np.std(ref)))), 2)
        if name == 'overlap':
            a, b = np.linalg.lstsq(np.column_stack((ref, x[section]-ref)), y[section], rcond=None)[0]
            stats['relative_improvement_db'] = (
                round(float(20*np.log10(abs(a)/max(1.e-6, abs(b)))), 2) if abs(a) > .02 else None)
        result[name] = stats
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--standard-ref', type=Path, nargs='+', required=True)
    parser.add_argument('--dialect-ref', type=Path, nargs='+', required=True)
    parser.add_argument('--standard-test', type=Path, required=True)
    parser.add_argument('--dialect-test', type=Path, required=True)
    parser.add_argument('--guest', type=Path)
    parser.add_argument('--hop-ms', type=int, choices=[120, 200], default=200)
    parser.add_argument('--mode', choices=['continuous', 'strict'], default='continuous')
    args = parser.parse_args()
    files = args.standard_ref + args.dialect_ref + [args.standard_test, args.dialect_test]
    if args.guest:
        files.append(args.guest)
    if len({f.resolve() for f in files}) != len(files):
        parser.error('录入、测试和旁人声音请使用不同文件。')
    torch.set_num_threads(1)
    models = load_models('cpu', enroll=True)
    first, second = (enroll(paths, models) for paths in (args.standard_ref, args.dialect_ref))
    clips = list(scenes(read(args.standard_test), read(args.dialect_test),
                        read(args.guest, .022) if args.guest else None))
    inference = load_models('cpu')
    report = dict(mode=args.mode, hop_ms=args.hop_ms, frame_ms=10)
    for label, other in [('standard_only', None), ('both', second)]:
        p = create_focus(first, *inference, alternate=other, mode=args.mode)
        report[label] = evaluate(p, clips, args.hop_ms * 16)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
