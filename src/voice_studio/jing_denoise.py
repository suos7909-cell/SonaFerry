"""16-band spectral successor to the owner's reconstructed Audcore JING.

The test.5 scalar detector/subtractive cascade is archived with REA evidence.
This version is a new phase-preserving WOLA design, not binary-equivalent
Audcore DSP. A 20 ms analysis window / 10 ms hop adds exactly 10 ms buffering.
No JIT compiler, device access, automatic noise learning or extra neural pass.
"""
import math

import numpy as np


PROFILE_VERSION = 2


def trimmed_noise_profile(powers):
    """Explicit three-second lower-80% power mean; never learn from speech."""
    values = np.asarray(powers, dtype=np.float64)
    if (values.ndim != 2 or values.shape[1] != 16 or not len(values)
            or not np.isfinite(values).all() or np.any(values < 0)):
        raise ValueError('底噪频带数据无效')
    take = max(1, len(values) * 4 // 5)
    profile = np.partition(values, take-1, axis=0)[:take].mean(axis=0)
    if float(profile.sum()) <= 1e-11:
        raise ValueError('未检测到有效声音，请检查麦克风后重试')
    return np.maximum(profile, 1e-12)


class JingDenoiser:
    sample_rate = 48000
    algorithm_delay_samples = 480
    profile_version = PROFILE_VERSION

    def __init__(self, profile=None):
        # Ensure every low band has FFT bins. The 16 bands describe stationary
        # noise; individual harmonic bins keep separate posterior SNR and gains.
        self.edges = np.array([0,100,180,270,400,550,750,1000,1400,
                               1900,2600,3600,5000,7000,10000,14000,24001])
        frequencies = np.fft.rfftfreq(960, 1/48000)
        self.band_index = np.clip(np.searchsorted(self.edges[1:], frequencies, side='right'), 0, 15)
        self.band_count = np.bincount(self.band_index, minlength=16)
        self.speech_floor = np.where((frequencies>=150)&(frequencies<=4000),.85,.55)
        self.voice_bins = (frequencies>=150)&(frequencies<=8000)
        self.window = np.sin(np.pi*(np.arange(960)+.5)/960)
        self.window_power = float(np.dot(self.window, self.window))
        self.set_profile(profile)
        self.reset()

    def set_profile(self, profile):
        values = np.zeros(16, dtype=np.float64) if profile is None else np.asarray(profile, dtype=np.float64)
        if values.shape != (16,) or not np.isfinite(values).all() or np.any(values < 0):
            raise ValueError('底噪频带配置无效')
        self.profile = values.copy()
        self.noise_spectrum = self.profile[self.band_index]

    def reset(self):
        self.previous = np.zeros(480, np.float32)
        self.overlap = np.zeros(480, np.float64)
        self.gains = np.ones(481, np.float64)
        self.previous_posterior = np.ones(481, np.float64)
        self.hold = 0
        self.last_speech_probability = 0.
        self.last_gains = self.gains.copy()
        self.voiced_peak = 0.
        self.fading_tail = False

    def process(self, samples, strength=25., speech_probability=0.):
        samples = np.ascontiguousarray(samples, dtype=np.float32)
        if samples.ndim != 1 or len(samples) % 480:
            raise ValueError('声核频带降噪需要连续 48 kHz 单声道和完整 10 ms 帧')
        if isinstance(strength, bool) or not math.isfinite(float(strength)) or not 0 <= strength <= 100:
            raise ValueError('频带抑制强度应为 0 至 100')
        if not np.isfinite(samples).all() or np.any(np.abs(samples)>1e6):
            samples = np.where(np.isfinite(samples)&(np.abs(samples)<=1e6),samples,0.).astype(np.float32)
        speech_probability = float(speech_probability)
        if not math.isfinite(speech_probability): speech_probability = 0.
        speech_probability = min(1., max(0., speech_probability))
        result = np.empty_like(samples)
        powers = np.empty((len(samples)//240,16),np.float64)
        floor = 10.**(-48.*float(strength)/100./20.)
        active = bool(np.any(self.profile>0)) and strength>0
        for index, frame in enumerate(samples.reshape(-1,480)):
            analysis = np.concatenate((self.previous,frame)).astype(np.float64)*self.window
            self.previous[:] = frame
            spectrum = np.fft.rfft(analysis)
            power = (spectrum.real*spectrum.real+spectrum.imag*spectrum.imag)/self.window_power
            bands = np.bincount(self.band_index,weights=power,minlength=16)/self.band_count
            # Two repeated windows retain the rack's 5 ms calibration protocol;
            # there are 300 independent 10 ms observations in a 3 second sample.
            powers[index*2:index*2+2] = bands
            if active:
                posterior = np.minimum(power/np.maximum(self.noise_spectrum,1e-12),1e6)
                instant = np.maximum(posterior-1.,0.)
                prior = .92*self.gains*self.gains*self.previous_posterior + .08*instant
                # Fast local onset evidence prevents a delayed VAD from shaving
                # first consonants. Smoothed prior preserves low-SNR continuations.
                prior = np.maximum(prior,.65*instant)
                target = np.sqrt(prior/(1.+prior))
                if speech_probability>=.15:
                    self.hold = 100
                elif self.hold:
                    self.hold -= 1
                presence = min(1.,speech_probability/.3)
                if self.hold: presence = max(presence,min(1.,self.hold/10.))
                # Broad VAD protection is deliberately bounded. Harmonic bins
                # remain separate, allowing noisy gaps to attenuate during speech.
                local_presence = np.clip((posterior-1.5)/4.,0.,1.)
                protected = np.maximum(local_presence,presence)
                minimum = floor+(np.maximum(floor,self.speech_floor)-floor)*protected
                target = np.maximum(target,minimum)
                excess_energy = float(np.maximum(power-self.noise_spectrum,0.)[self.voice_bins].sum())
                if speech_probability>=.15:
                    self.voiced_peak = max(excess_energy,self.voiced_peak*.998)
                # Relax only an observed fading continuation, not every speech
                # frame. The neural stage then receives intact weak endings.
                self.fading_tail = bool(self.hold and self.voiced_peak>1e-12
                    and excess_energy<self.voiced_peak*.15)
                if self.fading_tail:
                    target[self.voice_bins] = np.maximum(target[self.voice_bins],.98)
                # Smooth neighboring frequency bins and decay slowly into tails.
                target = np.convolve(np.pad(target,(1,1),mode='edge'),[.2,.6,.2],mode='valid')
                coefficient = np.where(target>self.gains,.85,.10)
                self.gains += (target-self.gains)*coefficient
                self.previous_posterior[:] = posterior
            else:
                # Smooth transition to a bypass without resetting the OLA phase.
                self.gains += (1.-self.gains)*.85
            self.last_gains = self.gains.copy()
            processed = np.fft.irfft(spectrum*self.gains,n=960)*self.window
            result[index*480:(index+1)*480] = processed[:480]+self.overlap
            self.overlap[:] = processed[480:]
        if not np.isfinite(result).all() or not np.isfinite(powers).all():
            self.reset()
            raise ValueError('频带降噪返回无效音频，请关闭增强后重试')
        return result,powers
