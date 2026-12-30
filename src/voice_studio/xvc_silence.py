"""Protect an X-VC output hop from sound generated on near-digital silence.

This is deliberately not a speech detector. Only the real current/lookahead
source span drives it; the model's 2.16-second history must never be supplied.
Model forward passes still run. Apply this envelope after output overlap and
before output resampling/publication.
"""
from __future__ import annotations

import numpy as np


class XvcSilenceGuard:
    sample_rate = 16000
    source_samples = 3840
    hop_samples = 1920
    hold_samples = 1920
    fade_samples = 320
    threshold = np.float32(1e-4)

    def __init__(self):
        phase = np.linspace(0., np.pi, self.fade_samples, dtype=np.float64)
        self._fade_in = ((1. - np.cos(phase)) * .5).astype(np.float32)
        self._counts = dict(active_hops=0, quiet_hops=0, held_hops=0,
                            held_samples=0, suppressed_hops=0, suppressed_samples=0,
                            fade_in_hops=0, fade_in_samples=0,
                            fade_out_hops=0, fade_out_samples=0,
                            reset_count=0, invalid_count=0)
        self.gain = 0.
        self.hold_remaining_samples = 0
        self.last_source_peak = 0.

    def reset(self):
        """Close immediately; retain diagnostic lifetime counters, never PCM."""
        self.gain = 0.
        self.hold_remaining_samples = 0
        self.last_source_peak = 0.
        self._counts['reset_count'] += 1

    @staticmethod
    def _valid(samples, length):
        return (isinstance(samples, np.ndarray) and samples.dtype == np.dtype('float32')
                and samples.shape == (length,) and np.isfinite(samples).all())

    def process(self, source, converted_hop):
        if not self._valid(source, self.source_samples) or not self._valid(converted_hop, self.hop_samples):
            self._counts['invalid_count'] += 1
            self.reset()
            raise ValueError('Silence guard requires finite float32 current/future[3840] and output hop[1920]')
        self.last_source_peak = float(np.max(np.abs(source)))
        active = self.last_source_peak >= float(self.threshold)
        self._counts['active_hops' if active else 'quiet_hops'] += 1
        envelope = np.ones(self.hop_samples, dtype=np.float32)
        if active:
            self.hold_remaining_samples = self.hold_samples
            if self.gain == 0.:
                envelope[:self.fade_samples] = self._fade_in
                self._counts['fade_in_hops'] += 1
                self._counts['fade_in_samples'] += self.fade_samples
            self.gain = 1.
        elif self.hold_remaining_samples:
            # One complete 120-ms quiet hop protects an existing speech tail.
            self.hold_remaining_samples -= self.hop_samples
            self._counts['held_hops'] += 1
            self._counts['held_samples'] += self.hop_samples
        elif self.gain:
            envelope.fill(0)
            envelope[:self.fade_samples] = 1. - self._fade_in
            self.gain = 0.
            self._counts['fade_out_hops'] += 1
            self._counts['fade_out_samples'] += self.fade_samples
        else:
            envelope.fill(0)
        suppressed = int(np.count_nonzero(envelope == 0))
        self._counts['suppressed_samples'] += suppressed
        self._counts['suppressed_hops'] += int(suppressed > 0)
        return converted_hop * envelope

    def snapshot(self):
        return dict(self._counts, threshold_peak=float(self.threshold),
                    threshold_dbfs=-80., sample_rate=self.sample_rate,
                    source_samples=self.source_samples, source_history_included=False,
                    hop_samples=self.hop_samples, hold_ms=120, fade_ms=20,
                    initial_state='closed', gain=self.gain,
                    hold_remaining_samples=self.hold_remaining_samples,
                    last_source_peak=self.last_source_peak,
                    speech_detection_claimed=False, gain_above_one=False)
