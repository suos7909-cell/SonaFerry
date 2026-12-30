"""Local CPU RNNoise; each state owns a continuous 48 kHz mono stream."""
import ctypes
import math
import sys
from pathlib import Path

import numpy as np


class VoiceDenoiser:
    frame_size = 480
    algorithm_delay_frames = 2

    def __init__(self, library: Path | None = None):
        if library is None:
            from .domain import app_root
            name = 'librnnoise.dylib' if sys.platform == 'darwin' else 'rnnoise.dll'
            library = app_root() / 'data/native' / name
        self.lib = ctypes.CDLL(str(library.resolve()))
        self.lib.rnnoise_create.argtypes = [ctypes.c_void_p]
        self.lib.rnnoise_create.restype = ctypes.c_void_p
        self.lib.rnnoise_destroy.argtypes = [ctypes.c_void_p]
        self.lib.rnnoise_destroy.restype = None
        self.lib.rnnoise_process_frame.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        self.lib.rnnoise_process_frame.restype = ctypes.c_float
        self.state = None
        self.reset()

    def reset(self):
        self.close()
        self.state = self.lib.rnnoise_create(None)
        if not self.state:
            raise RuntimeError('无法初始化本地人声降噪')
        self.speech_probability = 0.0
        self.frame_speech_probabilities = np.empty(0, dtype=np.float32)
        self._probability_history = (0.0, 0.0)
        self._dry_history = np.zeros(self.frame_size * self.algorithm_delay_frames, dtype=np.float32)
        self._residual_hold = 0
        self._residual_gain = 1.0
        positions = np.arange(1, self.frame_size + 1, dtype=np.float64)
        self._attack_decay = np.exp(-positions / 96.0)
        self._release_decay = np.exp(-positions / 4800.0)

    def process(self, samples, strength=0.5):
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or samples.size % self.frame_size:
            raise ValueError('降噪需要连续的 48 kHz、10 ms 整数倍单声道音频')
        if not self.state:
            raise RuntimeError('降噪状态已关闭')
        if not math.isfinite(float(strength)) or not 0 <= strength <= 1:
            raise ValueError('降噪强度应在 0 到 1 之间')
        if not np.isfinite(samples).all():
            samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
        # Keep the dry path aligned to RNNoise's fixed 20 ms delay. Mixing the
        # live input into delayed output would produce comb-filter/robotic audio.
        dry_stream = np.concatenate((self._dry_history, samples))
        delayed_dry = dry_stream[:samples.size]
        self._dry_history = dry_stream[-self._dry_history.size:].copy()
        # The C API expects float PCM on the signed 16-bit amplitude scale.
        source = np.ascontiguousarray(samples * 32768, dtype=np.float32)
        target = np.empty_like(source)
        probability = 0.0
        aligned = np.empty(source.size // self.frame_size, dtype=np.float32)
        previous_two, previous_one = self._probability_history
        source_address, target_address = source.ctypes.data, target.ctypes.data
        for index, offset in enumerate(range(0, source.size, self.frame_size)):
            current = float(self.lib.rnnoise_process_frame(
                self.state, target_address + offset * 4, source_address + offset * 4))
            # RNNoise 0.2 synthesizes delayed_X and overlap-adds a 20 ms
            # analysis window: output frame t belongs to input frame t-2.
            # Each VAD window overlaps two input frames, so both historical
            # estimates are useful conservative evidence for the output frame.
            # A block maximum would open unrelated noise frames in large blocks.
            aligned[index] = max(previous_two, previous_one)
            previous_two, previous_one = previous_one, current
            probability = max(probability, current)
        self._probability_history = (previous_two, previous_one)
        self.frame_speech_probabilities = aligned
        self.speech_probability = float(probability)
        cleaned = target / 32768
        if strength < .5:
            wet = float(strength) * 2
            # RNNoise/VAD still run, so moving the slider does not reset its
            # learned noise profile or change the stream's alignment.
            return cleaned * wet + delayed_dry * (1 - wet)
        # Above the full-RNNoise midpoint, attenuate residual non-speech noise.
        # Conservative VAD, a 180 ms tail and a slow release protect consonants;
        # another person's voice may still count as speech and cannot be promised
        # removable. This post-filter adds no buffering or algorithmic delay.
        floor = 10 ** (-24 * (float(strength) - .5) * 2 / 20)
        for index, frame in enumerate(cleaned.reshape(-1, self.frame_size)):
            probability = float(aligned[index])
            if probability >= .3:
                self._residual_hold = 18
                residual_target = 1.0
            elif self._residual_hold:
                self._residual_hold -= 1
                residual_target = 1.0
            else:
                # Avoid a binary VAD gate. Ambiguous quiet speech receives less
                # attenuation than confidently non-speech frames.
                confidence = min(1.0, max(0.0, probability / .3))
                residual_target = floor + (1 - floor) * confidence
            decay = self._attack_decay if residual_target > self._residual_gain else self._release_decay
            gains = residual_target + (self._residual_gain - residual_target) * decay
            frame *= gains
            self._residual_gain = float(gains[-1])
        return cleaned

    def close(self):
        if getattr(self, 'state', None):
            self.lib.rnnoise_destroy(self.state)
            self.state = None

    def __del__(self):
        self.close()
