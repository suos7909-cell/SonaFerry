"""A causal CPU gate for continuous 48 kHz mono audio.

Gain changes within each 10 ms frame; audio is neither buffered nor shifted.
Speech probability is optional, output-aligned evidence to preserve quiet speech,
not a reason to mute a frame. The amplitude detector works without RNNoise.
"""
import math

import numpy as np


class StreamingSoftGate:
    sample_rate = 48000
    frame_size = 480

    def __init__(self, *, hysteresis_db=6.0, hold_ms=120.0, attack_ms=2.0,
                 release_ms=80.0, floor_db=-24.0, speech_threshold=0.6, bypass_threshold_db=-60.0,
                 soft_vad=False):
        values = (hysteresis_db, hold_ms, attack_ms, release_ms, floor_db, speech_threshold, bypass_threshold_db)
        if not all(math.isfinite(float(value)) for value in values):
            raise ValueError('Gate parameters must be finite')
        if (hysteresis_db < 0 or hold_ms < 0 or attack_ms <= 0 or release_ms <= 0
                or not -120 <= floor_db <= 0 or not 0 <= speech_threshold <= 1
                or not -120 <= bypass_threshold_db <= 0 or type(soft_vad) is not bool):
            raise ValueError('Invalid gate timing, gain or speech threshold')
        self.hysteresis_db = float(hysteresis_db)
        self.hold_frames = math.ceil(hold_ms / 10)
        self.floor = 10.0 ** (floor_db / 20.0)
        self.speech_threshold = float(speech_threshold)
        self.bypass_threshold_db = float(bypass_threshold_db)
        self.soft_vad = soft_vad
        # Precompute sample gain ramps instead of a Python loop per sample.
        positions = np.arange(1, self.frame_size + 1, dtype=np.float64)
        self._attack_decay = np.exp(-positions / (attack_ms * 48))
        self._release_decay = np.exp(-positions / (release_ms * 48))
        self.reset()

    def reset(self):
        self._open = False
        self._hold_remaining = 0
        self._gain = self.floor

    def process(self, samples, threshold_db, speech_probabilities=None):
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or samples.size % self.frame_size:
            raise ValueError('Gate requires mono audio in complete 10 ms frames')
        if not math.isfinite(float(threshold_db)):
            raise ValueError('Gate threshold must be finite')
        if threshold_db <= self.bypass_threshold_db:
            # Clearing the detector here also makes toggling the gate deterministic.
            self.reset()
            return samples
        frame_count = samples.size // self.frame_size
        if speech_probabilities is not None:
            probabilities = np.asarray(speech_probabilities, dtype=np.float32)
            if probabilities.ndim != 1 or probabilities.size != frame_count:
                raise ValueError('Provide one aligned speech probability per audio frame')
        else:
            probabilities = None
        if not np.isfinite(samples).all():
            samples = np.nan_to_num(samples, nan=0.0, posinf=0.0, neginf=0.0)
        output = np.empty_like(samples)
        opening_level = 10.0 ** (float(threshold_db) / 20.0)
        closing_level = opening_level * 10.0 ** (-self.hysteresis_db / 20.0)
        frame_levels = np.sqrt(np.mean(samples.reshape(-1, self.frame_size).astype(np.float64) ** 2, axis=1))
        for index, frame in enumerate(samples.reshape(-1, self.frame_size)):
            # Float64 accumulation also keeps very small/large finite PCM stable.
            level = frame_levels[index]
            speech = (probabilities is not None
                      and np.isfinite(probabilities[index])
                      and probabilities[index] >= self.speech_threshold)
            if level >= opening_level or speech:
                self._open = True
                self._hold_remaining = self.hold_frames
            elif self._open:
                if level >= closing_level:
                    self._hold_remaining = self.hold_frames
                elif self._hold_remaining:
                    self._hold_remaining -= 1
                else:
                    self._open = False
            target = 1.0 if self._open else self.floor
            if (not self._open and self.soft_vad and probabilities is not None
                    and np.isfinite(probabilities[index]) and self.speech_threshold > 0):
                confidence = min(1., max(0., float(probabilities[index]) / self.speech_threshold))
                # Ambiguous quiet speech is not equivalent to definite noise.
                # Preserve partial gain without turning the binary detector on.
                target = self.floor + (1-self.floor) * confidence**2
            decay = self._attack_decay if target > self._gain else self._release_decay
            gains = target + (self._gain - target) * decay
            start = index * self.frame_size
            np.multiply(frame, gains, out=output[start:start + self.frame_size])
            self._gain = float(gains[-1])
        return output
