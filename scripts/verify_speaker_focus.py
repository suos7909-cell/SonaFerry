"""Evaluate speaker extraction on local AISHELL-1 WAVs. No live mic or stored profile.

Pass a folder containing four 16 kHz WAVs per speaker. Sorted utterances 1
and 2 supply 9 seconds of reading, 3 and 4 are held out for mixtures. No
samples, names from the OS or enrollment features are written to the report.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sys
import tempfile
import time

import numpy as np
import soundfile as sf
import soxr
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio.speaker_enroll_entry import enroll_audio
from voice_studio.speaker_focus import create_focus, deserialize, load_models
from voice_studio.speaker_profile import SpeakerProfile


def normalize(x, rms=.04):
    x = np.asarray(x, dtype=np.float32)
    dev = float(np.std(x))
    if dev < 1.e-5 or not np.isfinite(x).all():
        raise ValueError('Invalid or silent test clip')
    return (x-np.mean(x))*np.float32(rms/dev)


def read(path, *, trim=True):
    x, rate = sf.read(path, dtype='float32')
    if rate != 16000 or x.ndim != 1:
        raise ValueError('Expected 16 kHz mono PCM')
    if not trim:
        return normalize(x)
    voiced = np.flatnonzero(abs(x) > .04*np.max(abs(x)))
    return normalize(x[max(0, voiced[0]-720):voiced[-1]+800])


def corpus(folder):
    groups = defaultdict(list)
    for path in sorted(folder.glob('*.wav')):
        match = re.fullmatch(r'BAC009(S\d{4})W\d+', path.stem)
        if match:
            groups[match[1]].append(path)
    if len(groups) < 5 or any(len(paths) != 4 for paths in groups.values()):
        raise ValueError('Expected four distinct AISHELL utterances per speaker, at least five speakers')
    return {k: [read(p, trim=i>=2) for i,p in enumerate(v)] for k,v in groups.items()}, {
        k: [p.stem for p in v] for k,v in groups.items()}


def reflection(x, rng, strength):
    from scipy.signal import fftconvolve
    h = rng.normal(size=4800) * np.exp(-np.arange(4800)/720)
    h[:445] = 0.
    h[880] += 16.
    h[1200] -= 12.
    h *= strength/np.linalg.norm(h)
    h[0] = 1.
    return normalize(fftconvolve(x,h)[:len(x)])


def scenario(samples, index, kind):
    """Guest / enrolled / guest again / simultaneous. No pause in handoff."""
    rng = np.random.default_rng(7200 + index)
    ids = sorted(samples)
    pick = lambda delta: ids[(index+delta) % len(ids)]
    def voice(person):
        segments = samples[person][2:]
        if kind != 'clean':
            segments = segments[::-1]
        return normalize(np.concatenate(segments)[:56000])
    x = voice(pick(0))
    guests = [pick({'clean':1, 'room':2, 'handoff':3}[kind])]
    y = voice(guests[0])
    if kind == 'room':
        guests.append(pick(4))
        x = reflection(x, rng, .15)
        y = normalize(reflection(y,rng,.32) + reflection(voice(guests[1]),rng,.42), .024)
    gap = {'clean':7200, 'room':4800, 'handoff':0}[kind]
    lead = (index*320+480) % 3200
    pause = np.zeros(gap, np.float32)
    mixture = np.concatenate((np.zeros(lead, np.float32), y, pause, x, pause, y, pause, x+y))
    if kind == 'room':
        mixture += normalize(rng.normal(size=len(mixture)), .00125)
    return x, y, mixture, guests, lead, gap


def db(power):
    return round(float(10*np.log10(max(float(power), 1.e-12))), 2)


def evaluate(processor, scene, size):
    x, y, mixture, guests, lead, gap = scene
    processor.reset()
    delay = processor.lookahead+processor.separator.delay
    padded = np.pad(mixture, (0, delay + (-(len(mixture)+delay)) % size))
    blocks, masks, times = [], [], []
    for block in padded.reshape(-1, size):
        started = time.perf_counter()
        blocks.append(processor.process16(block))
        times.append((time.perf_counter()-started)*1000.)
        masks.append(processor.mask.copy())
    yout = np.concatenate(blocks)[delay:delay+len(mixture)]
    mask = np.concatenate(masks)[delay:delay+len(mixture)]
    n = len(x)
    def piece(v,i):
        start = lead+i*(n+gap)
        return v[start:start+n]
    a,b,c,d = (piece(yout,i) for i in range(4))
    def passed(i):
        return round(float(np.sum((x*piece(mask,i))**2)/(x@x)), 4)
    def similarity(v):
        return round(float((x@v)/np.sqrt(max(1.e-12,float((x@x)*(v@v))))),4)
    # Relative gain on the two known source components. A zeroed mixture
    # is a miss and must not be scored as successful suppression.
    ca, cb = np.linalg.lstsq(np.column_stack((x,y)),d,rcond=None)[0]
    improvement = db((abs(ca)/max(1.e-6,abs(cb)))**2) if abs(ca) > .02 else None
    return dict(guests=guests,hop_ms=size//16,delay_ms=delay/16,
                first_guest_db=db((a@a)/(y@y)),second_guest_db=db((c@c)/(y@y)),
                target_mask_energy_fraction=passed(1),mixed_mask_energy_fraction=passed(3),
                target_gain_db=db((b@b)/(x@x)),target_correlation=similarity(b),
                mixed_correlation=similarity(d),mixed_projection_gain_db=improvement,
                extraction_p95_ms=round(float(np.percentile(times,95)),2),
                extraction_over_budget=sum(t > size/16 for t in times))


def summarize(rows):
    if not rows:
        return {}
    guest = [r[k] for r in rows for k in ('first_guest_db','second_guest_db')]
    gain = [r['mixed_projection_gain_db'] for r in rows if r['mixed_projection_gain_db'] is not None]
    return dict(scenes=len(rows),guest_intervals=len(guest),
        guest_below_minus_30_db=sum(v<=-30 for v in guest),guest_worst_db=max(guest),
        target_mask_energy_mean=round(float(np.mean([r['target_mask_energy_fraction'] for r in rows])),4),
        target_mask_energy_median=round(float(np.median([r['target_mask_energy_fraction'] for r in rows])),4),
        mixed_mask_energy_mean=round(float(np.mean([r['mixed_mask_energy_fraction'] for r in rows])),4),
        mixed_improved=sum(v>0 for v in gain),mixed_missed=len(rows)-len(gain),
        mixed_projection_median_db=round(float(np.median(gain)),2) if gain else None,
        mixed_projection_worst_db=min(gain) if gain else None)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('folder', type=Path)
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(1)
    samples, files = corpus(args.folder)
    enrollment = load_models('cpu', enroll=True)
    extraction = load_models('cpu')
    rows, rejected = [], {}
    kinds = ('clean','room','handoff')
    for index, key in enumerate(sorted(samples)):
        audio = np.concatenate(samples[key][:2])[:144000]
        if len(audio) != 144000:
            raise ValueError('Need nine seconds of enrollment for '+key)
        try:
            payload = enroll_audio(soxr.resample(audio,16000,48000), *enrollment)
        except ValueError as error:
            rejected[key] = str(error)
            continue
        with tempfile.TemporaryDirectory() as folder:
            profile = SpeakerProfile(Path(folder))
            profile.store(payload)
            features = deserialize(profile.read_active())
            profile.delete()
        processor = create_focus(features, *extraction)
        for scene_index, kind in enumerate(kinds):
            size = 1920 if (index+scene_index)%2 else 3200
            metrics = evaluate(processor,scenario(samples,index,kind),size)
            rows.append(dict(target=key, scene=kind, **metrics))
        print(key, 'verified', flush=True)
    report = dict(corpus='AISHELL-1',files=files,rejected=rejected,rows=rows,
                  summary={k:summarize([r for r in rows if r['scene']==k]) for k in kinds})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    print(json.dumps(report['summary'], ensure_ascii=False))
    if rejected:
        print('Rejected profiles',rejected)
    if not rows:
        raise RuntimeError('No evaluation clips processed')


if __name__ == '__main__':
    main()
