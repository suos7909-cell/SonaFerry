"""Send an explicit WAV into the virtual mic and verify two independent readers."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
import time


def compare_capture(reference, captured):
    import numpy as np
    from scipy.signal import correlate
    ref = np.asarray(reference, dtype=np.float64)
    cap = np.asarray(captured, dtype=np.float64)
    if ref.ndim != 1 or cap.ndim != 1 or not ref.size or cap.size < ref.size:
        raise ValueError('Captured stream is too short')
    if not np.isfinite(ref).all() or not np.isfinite(cap).all() or np.linalg.norm(ref) < 1e-6:
        raise ValueError('Invalid or silent reference/capture')
    correlation = correlate(cap, ref, mode='valid', method='fft')
    lag = int(np.argmax(correlation))
    aligned = cap[lag:lag + ref.size]
    similarity = float(np.dot(aligned, ref) / max(np.linalg.norm(aligned) * np.linalg.norm(ref), 1e-12))
    gain = float(np.dot(aligned, ref) / np.dot(ref, ref))
    tail = cap[lag + ref.size + 4800:]
    tail_peak = float(np.max(np.abs(tail))) if len(tail) >= 4800 else None
    return dict(passed=similarity > .995 and .98 < gain < 1.02 and tail_peak is not None and tail_peak < 1e-5,
                similarity=similarity, gain=gain, lag_frames=lag, silent_tail_peak=tail_peak,
                finite=True, peak=float(np.max(np.abs(cap))))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True, help='Known WAV, ideally the converted voice-pipeline output')
    parser.add_argument('--output-dir', type=Path, required=True, help='New directory for captured WAVs and report')
    parser.add_argument('--seconds', type=float, default=4)
    args = parser.parse_args(argv)
    if not math.isfinite(args.seconds) or not 1 <= args.seconds <= 30:
        parser.error('--seconds must be between 1 and 30')
    if args.output_dir.exists():
        parser.error('--output-dir already exists')
    args.output_dir.mkdir(parents=True)
    report = dict(schema='voxmod-mac-virtual-mic-check-v1', passed=False,
                  installed_hal_test=False, physical_microphone_opened=False,
                  physical_latency_measured=False, obs_tested=False, game_tested=False)
    try:
        import numpy as np
        import sounddevice as sd
        import soundfile as sf
        from scipy.signal import resample_poly
        from .macos_audio import devices, is_virtual_microphone, VIRTUAL_MIC_UID
        rows = [row for row in devices() if row['uid'] == VIRTUAL_MIC_UID and is_virtual_microphone(row)]
        if len(rows) != 1:
            raise RuntimeError('未检测到唯一的声域虚拟麦克风。请安装本地驱动包，重启 Mac 后再验证。')
        row = rows[0]
        report.update(device_uid=row['uid'], device_name=row['name'])
        info = sf.info(str(args.input))
        if not 8000 <= info.samplerate <= 192000 or not 1 <= info.channels <= 8:
            raise ValueError('Unsupported WAV sample rate/channel count')
        audio, rate = sf.read(args.input, frames=math.ceil(args.seconds * info.samplerate), dtype='float32', always_2d=True)
        mono = audio.mean(axis=1)
        if not len(mono) or not np.isfinite(mono).all() or np.max(np.abs(mono)) > 1:
            raise ValueError('Invalid WAV input')
        if rate != 48000:
            divisor = math.gcd(rate, 48000)
            mono = resample_poly(mono, 48000 // divisor, rate // divisor).astype(np.float32)
        if np.sqrt(np.mean(mono ** 2)) < 1e-5:
            raise ValueError('WAV input is silent')
        # Distinct channels expose accidental swapping, downmixing and duplication.
        reference = np.column_stack((mono, mono * .5)).astype(np.float32)
        prefix, tail = 24000, 96000
        payload = np.pad(reference, ((prefix, tail), (0, 0)))
        capacity = len(payload) + 48000
        captured = [np.zeros((capacity, 2), dtype=np.float32) for _ in range(2)]
        offsets, cursor, statuses = [0, 0], [0], []
        def playback(output, count, timing, status):
            if status:
                statuses.append(str(status))
            begin = cursor[0]
            copied = min(count, max(0, len(payload) - begin))
            output.fill(0)
            if copied:
                output[:copied] = payload[begin:begin + copied]
            cursor[0] += count
        def reader(number):
            def capture(data, count, timing, status):
                if status:
                    statuses.append(str(status))
                begin = offsets[number]
                copied = min(count, capacity - begin)
                if copied > 0:
                    captured[number][begin:begin + copied] = data[:copied]
                    offsets[number] += copied
            return capture
        common = dict(device=row['index'], channels=2, samplerate=48000, blocksize=480, dtype='float32', latency='high')
        with ExitStack() as stack:
            streams = [stack.enter_context(sd.InputStream(**common, callback=reader(i))) for i in range(2)]
            streams.append(stack.enter_context(sd.OutputStream(**common, callback=playback)))
            report['installed_hal_test'] = True
            deadline = time.monotonic() + capacity / 48000 + 5
            while min(offsets) < capacity:
                if not all(stream.active for stream in streams):
                    raise RuntimeError('Virtual microphone stream stopped unexpectedly')
                if time.monotonic() > deadline:
                    raise TimeoutError('Virtual microphone capture timed out')
                time.sleep(.02)
        report['readers'] = []
        for number, capture in enumerate(captured):
            channels = [compare_capture(reference[:, channel], capture[:, channel]) for channel in range(2)]
            file = args.output_dir / f'virtual-mic-reader-{number + 1}.wav'
            sf.write(file, capture, 48000, subtype='FLOAT')
            report['readers'].append(dict(channels=channels, file=str(file.resolve())))
        report.update(passed=not statuses and all(ch['passed'] for reader in report['readers'] for ch in reader['channels']),
                      callback_status=statuses, input_file=str(args.input.resolve()),
                      input_sha256=hashlib.sha256(args.input.read_bytes()).hexdigest(),
                      source_seconds=len(reference) / 48000)
    except Exception as error:
        report.update(error_type=type(error).__name__, error=str(error))
    (args.output_dir / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False), flush=True)
    return 0 if report['passed'] else 1
