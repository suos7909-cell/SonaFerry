"""Short-lived enrollment worker. No PCM in files, logs or IPC."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if __name__ == '__main__':
    sys.path.insert(0, str(ROOT/'src'))
    for variable in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS'):
        os.environ[variable] = '1'

import numpy as np

SECONDS, FRAMES = 9, 960
BLOCKS = SECONDS*48000//FRAMES


def checked_microphone(device, key):
    from voice_studio.audio_inventory import is_physical_microphone
    if not is_physical_microphone(device) or not key or device.get('key') != key:
        raise ValueError('无法确认当前实体麦克风。请刷新设备列表，选择 Windows WASAPI 麦克风。')
    return device


def capture(sd, device, emit):
    from voice_studio.worker import capture_channels
    extra = sd.WasapiSettings(auto_convert=True)
    channels = capture_channels(sd, device, extra)
    audio = np.empty((BLOCKS, FRAMES), dtype=np.float32)
    with sd.InputStream(device=device['index'], samplerate=48000, channels=channels, blocksize=FRAMES,
                        dtype='float32', latency='high', extra_settings=extra) as stream:
        emit('progress', phase='capturing', progress=0, level=0)
        for i, row in enumerate(audio):
            samples, overflow = stream.read(FRAMES)
            if (overflow or samples.shape != (FRAMES, channels)
                    or not np.isfinite(samples).all()):
                raise ValueError('麦克风输入中断，本次未保存。请检查连接后重试。')
            row[:] = samples.mean(axis=1, dtype=np.float32)
            if (i+1) % 5 == 0:
                peak = float(np.max(np.abs(audio[i-4:i+1])))
                level = min(100, round(max(0., 20*np.log10(max(1.e-6, peak))+60)*100/60))
                emit('progress', phase='capturing', progress=round((i+1)*100/BLOCKS), level=level)
    return audio.ravel()


def enroll_audio(audio, graph, encoder):
    import soxr
    from voice_studio.denoise import VoiceDenoiser
    from voice_studio.speaker_focus import create_features, serialize
    if (audio.shape != (SECONDS*48000,) or not np.isfinite(audio).all()
            or np.mean(np.abs(audio) > .985) > .002):
        raise ValueError('录入不完整或麦克风过载，请检查音量后重试。')
    denoiser = VoiceDenoiser()
    try:
        delay = denoiser.algorithm_delay_frames
        denoiser.process(np.pad(audio, (0, delay*denoiser.frame_size)))
        speech = denoiser.frame_speech_probabilities[delay:]
    finally:
        denoiser.close()
    mono = soxr.resample(audio, 48000, 16000)
    return serialize(create_features(mono, speech, graph, encoder))


def run(key, directory, emit):
    from voice_studio.speaker_profile import SpeakerProfile
    from voice_studio.speaker_focus import load_models
    from voice_studio.runtime import choose_device
    from voice_studio.audio_inventory import query_audio_devices
    emit('progress', phase='preparing', progress=0, level=0)
    import torch
    import sounddevice as sd
    torch.set_num_threads(3)
    graph, encoder = load_models('cpu', enroll=True)
    device = checked_microphone(choose_device(query_audio_devices(refresh=True), key, 'input'), key)
    audio = capture(sd, device, emit)
    try:
        emit('progress', phase='checking', progress=100, level=0)
        payload = enroll_audio(audio, graph, encoder)
    finally:
        audio.fill(0)
    SpeakerProfile(directory).store(payload)
    emit('completed')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input-key', required=True)
    parser.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    output = sys.stdout
    output.reconfigure(encoding='utf-8', errors='replace')
    def emit(event, **data):
        print(json.dumps(dict(event=event, **data), ensure_ascii=False, allow_nan=False),
              file=output, flush=True)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            run(args.input_key, args.directory, emit)
        return 0
    except ValueError as error:
        emit('error', message=str(error)[:240])
    except Exception:
        emit('error', message='未能完成声纹录入，请检查麦克风权限、连接和本地模型。')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
