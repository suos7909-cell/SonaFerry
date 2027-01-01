"""Streaming input hum rejection and a source-aligned RVC silence envelope."""
from __future__ import annotations

import numpy as np


class VoiceCleanup:
    """48 kHz mono DSP. No audio is delayed, copied into the output, or sent away.

    The denoised, time-aligned source is used *only* to set output gain. Requiring
    a strong 50/60 Hz fundamental before engaging the automatic harmonic filters
    avoids treating a normal 100/120 Hz speaking voice as mains noise.
    """
    rate = 48000
    hop = 480

    def __init__(self, mode='auto'):
        from scipy.signal import butter, iirnotch
        if mode not in ('auto', '50', '60', 'off'):
            raise ValueError('除电流声档位无效')
        self.mode = mode
        self.highpass = butter(2, 45, btype='highpass', fs=self.rate, output='sos')
        self.filters = {}
        for hz in (50, 60):
            self.filters[hz] = np.stack([np.concatenate(iirnotch(f, q, fs=self.rate))
                                         for f, q in [(hz, 12), (hz*2, 30), (hz*3, 40)]])
        n = np.arange(self.rate//5)
        self.basis = np.exp(2j*np.pi*np.outer([50.,60.], n)/self.rate) * (2./len(n))
        x = np.arange(1, self.hop+1, dtype=np.float32)
        self.attack = np.exp(-x/80.)
        self.release = np.exp(-x/1584.)
        self.reset()

    def reset(self):
        self.history = np.zeros(self.rate//5, dtype=np.float64)
        self.hp_state = np.zeros((1,2))
        self.line_state = {hz: np.zeros((3,2)) for hz in (50,60)}
        self.blend = {hz: float(self.mode == str(hz)) for hz in (50,60)}
        self.active = int(self.mode) if self.mode in ('50','60') else 0
        self.hang = self.energy_hold = 0
        self.gain = 0.
        self.cold = True

    def _detect(self, pcm):
        n = min(len(pcm), len(self.history))
        if n < len(self.history):
            self.history[:-n] = self.history[n:]
        self.history[-n:] = pcm[-n:]
        energy = np.mean(self.history**2)
        power = np.abs(np.einsum('ij,j->i', self.basis, self.history))**2 / 2.
        strongest = int(power.argmax())
        if power[strongest] > max(2.5e-7, energy * .20) and power[strongest] > 3 * power[1-strongest]:
            self.active = (50,60)[strongest]
            self.energy_hold = self.rate
        else:
            self.energy_hold = max(0, self.energy_hold-len(pcm))
            if not self.energy_hold:
                self.active = 0

    def apply_input(self, samples):
        if self.mode == 'off' or not len(samples):
            return samples
        # A hardware mute can begin BETWEEN callback boundaries. Only reset
        # across exact digital silence (4 ms), never a soft spoken consonant.
        zero = samples == 0
        if not np.any(samples):
            self._mute()
            return samples
        gap = self.rate // 250
        if np.count_nonzero(zero) >= gap:
            edges = np.flatnonzero(np.diff(np.r_[False, zero, False])).reshape(-1, 2)
            gaps = edges[edges[:, 1] - edges[:, 0] >= gap]
            if len(gaps):
                out = np.zeros_like(samples, dtype=np.float32)
                start = 0
                for left, right in gaps:
                    if left > start:
                        out[start:left] = self._filter(samples[start:left])
                    self._mute()
                    start = right
                if start < len(samples):
                    out[start:] = self._filter(samples[start:])
                return out
        return self._filter(samples)

    def _mute(self):
        # Preserve the output release envelope. A returning device may be
        # completely clean, so re-detect before notching its first syllable.
        if self.mode == 'auto':
            self.active = self.energy_hold = 0
            self.blend[50] = self.blend[60] = 0.
        self.cold = True
        self.hp_state.fill(0.)
        self.history.fill(0.)
        for state in self.line_state.values():
            state.fill(0.)

    def _prime(self, samples):
        """Avoid emitting an IIR start-up transient for a continuous mains tone.

        Only use complete, strongly repeating cycles with a dominant fundamental.
        No recorded speech is buffered or replayed. This runs at most once on
        start or unmute, using samples already in the current block.
        """
        from scipy.signal import sosfilt, sosfilt_zi
        if len(samples) < self.rate // 25:
            return
        energy = float(np.var(samples))
        if energy < 1e-10:
            self.hp_state = sosfilt_zi(self.highpass) * float(np.mean(samples))
            return
        for i, hz in enumerate((50, 60)):
            if self.mode != 'auto' and self.active != hz:
                continue
            period = self.rate // hz
            if np.mean((samples[period:] - samples[:-period])**2) > energy * .004:
                continue
            cycle = samples[:len(samples)//period*period].reshape(-1, period).mean(0)
            fundamental = abs(np.dot(self.basis[i, :period], cycle) * (len(self.history)/period))
            if fundamental**2 / 2 <= max(2.5e-7, energy*.20):
                continue
            # Settle the filters with one second of the repeating period.
            steady, self.hp_state = sosfilt(self.highpass, np.tile(cycle, hz), zi=self.hp_state)
            _, self.line_state[hz] = sosfilt(self.filters[hz], steady, zi=self.line_state[hz])
            self.active = hz
            self.blend[hz] = 1.
            self.energy_hold = self.rate
            return

    def _filter(self, samples):
        from scipy.signal import sosfilt
        if self.cold:
            self.cold = False
            self._prime(samples)
        pcm, self.hp_state = sosfilt(self.highpass, samples, zi=self.hp_state)
        if self.mode == 'auto':
            self._detect(pcm)
        result = pcm.copy()
        for hz in (50,60):
            if self.mode != 'auto' and self.active != hz:
                continue
            clean, self.line_state[hz] = sosfilt(self.filters[hz], pcm, zi=self.line_state[hz])
            goal = float(hz == self.active)
            current = self.blend[hz]
            if goal == current:
                if goal:
                    result += clean - pcm
                continue
            # Smooth the transition; the inactive branch was kept warm.
            count = min(1440, len(pcm))
            result[:count] += np.linspace(current, goal, count) * (clean[:count] - pcm[:count])
            if goal:
                result[count:] += clean[count:] - pcm[count:]
            self.blend[hz] = goal
        return result.astype(np.float32)

    def apply_output(self, reference, converted):
        if self.mode == 'off':
            return converted
        if reference.shape != converted.shape or reference.ndim != 1 or len(reference) % self.hop:
            raise ValueError('静音保护需要已对齐的 10 毫秒音频帧')
        levels = np.sqrt(np.mean(reference.reshape(-1,self.hop)**2, axis=1))
        result = np.empty_like(converted)
        for level, src, dest in zip(levels, converted.reshape(-1,self.hop), result.reshape(-1,self.hop)):
            # Gate only a near-empty input. A soft syllable sustains a prior
            # utterance. A natural pause preserves 150 ms before a slow release.
            if level >= (.00028 if self.hang else .00075):
                self.hang = 15
            elif self.hang:
                self.hang -= 1
            target = 1. if self.hang else float(np.clip((level-.00014)/.00061, 0., 1.))
            if self.gain == target:
                np.multiply(src, target, out=dest)
            else:
                decay = self.attack if target > self.gain else self.release
                ramp = target + (self.gain-target) * decay
                np.multiply(src, ramp, out=dest)
                self.gain = target if abs(float(ramp[-1])-target)<1e-6 else float(ramp[-1])
        return result
