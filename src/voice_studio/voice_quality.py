"""Causal output protection and confidence-aware overlap selection, on CPU."""
import math
import numpy as np

from .line_noise import VoiceCleanup
from scipy.signal import correlate, lfilter, butter
from .speech_overlap import blend_speech_overlap


def content_encoder_gain(audio_16k, *, profile=None, pitch=0):
    """Set one attenuation for a complete rolling HuBERT context.

    Strong nasal tails can change the encoding of the next weak fricative.
    Preserve the relative levels *within* the window, including the part
    reused across blocks. The existing window is the only history.
    """
    frames = audio_16k.reshape(-1, 160)
    if len(frames) < 10:
        return 1.
    power = np.einsum('ij,ij->i', frames, frames) / 160
    if power.max() <= (.013 if profile else .032) ** 2:
        return 1.
    # First-difference energy relative to signal power measures spectral
    # brightness. Look for at least 30 ms of low-frequency voicing within
    # 100 ms, then 20 ms of substantially quieter, broadband articulation.
    # Reject silence, single clicks and strong sustained sibilants.
    delta = np.diff(frames, axis=1)
    brightness = np.einsum('ij,ij->i', delta, delta) / (159 * np.maximum(power, 1.e-12))
    # A v1 network previously received unscaled content. Keep it that way
    # outside sustained runs, including isolated fricatives and pauses.
    base = (1. if profile == 'linked_v1' else
            _tail_gain(power, brightness, profile == 'nuomi'))
    if profile is None:
        return base
    return _repeated_gain(power, brightness, base, profile, pitch)


def _tail_gain(power, brightness, linked_speech):
    if not linked_speech and power.max() <= .032 ** 2:
        return 1.
    voiced = np.where(brightness < .075, power, 0.)
    windows = np.lib.stride_tricks.sliding_window_view(voiced, 10)
    prior = np.partition(windows, -3, axis=1)[:, -3]
    # Scale the presence floor down with quieter voicing, but never
    # change the floor for the original isolated-tail detector.
    floor = np.clip(prior * .022 ** 2, .0004 ** 2, .00085 ** 2) if linked_speech else .00085 ** 2
    weak = ((brightness[9:] > .45) & (brightness[9:] < 2.) &
            (power[9:] > np.maximum(floor, prior * .01 ** 2)) &
            (power[9:] < prior * .12 ** 2))
    hits = np.flatnonzero(weak[:-1] & weak[1:]) + 1
    if not len(hits):
        return 1.
    # Hold across nearby syllables, then ease out as the evidence ages.
    age = len(prior) - 1 - hits
    levels = np.sqrt(prior[hits]) * np.clip((140 - age) / 60., 0., 1.)
    if linked_speech:
        levels *= np.minimum(power[hits + 8], power[hits + 9]) > .00085 ** 2
    level = float(np.max(levels))
    # An isolated tail has no following syllable to protect.
    isolated = max(1. / 16, .032 / max(level, .032))
    if not linked_speech:
        return isolated

    return _linked_content_gain(power, brightness, hits, prior, age, isolated)


def _linked_content_gain(power, brightness, hits, prior, age, isolated):
    """Nuomi v2 calibration. The decoder's useful input range varies by voice."""
    # Eight voiced frames give a robust upper level, independent of one
    # transient. Keep the voicing gate relative for quiet microphones.
    sustained = np.where(brightness < .18, power, 0.)
    reference = float(np.sqrt(np.partition(sustained, -8)[-8]))
    floor = min(.013, max(.004, .10 * reference))

    # The level *before* the weak onset falls with the nasal tail. Using
    # just that level in a run can alternately overdrive adjacent vowels
    # and change gain as older tails leave the rolling window. Require
    # voicing to come back for >= 60 ms within 160 ms. Inspect only frames
    # already captured, including when the transition straddles two blocks.
    end = hits + 10  # exclusive end in full-frame coordinates (9-frame offset)
    active = (brightness < .085) & (power > floor ** 2)
    counts = np.cumsum(active, dtype=np.int32)
    after = counts[np.minimum(end + 16, len(power)) - 1] - counts[end - 1]
    # Don't apply the extra cut to clearly audible sibilants. Both
    # frames must be at least ~21 dB below the preceding voiced level.
    air = np.maximum(power[end - 1], power[end - 2])
    linked = (after >= 6) & (prior[hits] > .013 ** 2) & (air < prior[hits] * .09 ** 2)
    if not np.any(linked):
        return isolated

    # Count each fricative once. Short recoveries need less cut to retain
    # the ending. Neither a partial block nor uninterrupted voicing gives
    # reliable evidence of the gap after a sustained syllable.
    last = np.r_[np.diff(hits) > 1, True]
    complete = after[linked & last & (age >= 16) & (age <= 128) & (after < 16)]
    support = float(np.median(complete)) if len(complete) else 0.
    target = .018 - .007 * min(1., max(0., support - 12.))
    linked_gain = max(1. / 20, target / max(reference, target))
    weight = min(1., max(0., (128 - int(age[linked].min())) / 40.))
    return isolated + weight * (min(isolated, linked_gain) - isolated)


# Target RMS at the 16 kHz content encoder, never at the microphone,
# pitch tracker or output. Only measured checkpoint families are enabled.
_RUN_TARGET = {'nuomi': .010, 'muchuan': .005, 'linked_v1': .009, 'linked_v2': .009}


def _repeated_gain(power, brightness, base, profile, pitch):
    """Identify two separate transitions inside already captured history."""
    target = _RUN_TARGET.get(profile)
    if target is None or len(power) < 34:
        return base
    voiced = brightness < .11
    reference = float(np.sqrt(np.partition(np.where(voiced, power, 0.), -8)[-8]))
    if reference < .013:
        return base

    # The upper brightness limit of the single-tail detector misses brighter
    # weak onsets. Only admit those with voiced support on BOTH sides.
    air = ((brightness > .40) & (brightness < 2.95) &
           (power > max(.0004, .009 * reference) ** 2) &
           (power < (.083 * reference) ** 2))
    ends = np.flatnonzero(air[1:] & air[:-1]) + 2
    if len(ends) < 2:
        return base
    loud = voiced & (power > max(.005, .23 * reference) ** 2)
    count = np.empty(len(power) + 1, dtype=np.int32)
    count[0] = 0
    np.cumsum(loud, dtype=np.int32, out=count[1:])
    before = count[ends - 2] - count[np.maximum(0, ends - 18)]
    after = count[np.minimum(len(power), ends + 18)] - count[ends]
    ends = ends[(before >= 5) & (after >= 7)]
    # Consecutive 10 ms observations of one burst must count only once.
    gaps = np.flatnonzero(np.diff(ends) >= 14)
    if not len(gaps) or ends[-1] - ends[gaps[-1]] > 85:
        return base
    age = len(power) - ends[-1]
    if age >= 116:
        return base
    # Release over 280 ms, without any persistent state across sessions.
    weight = min(1., (116 - age) / 28.)
    if profile == 'muchuan' and pitch < -4:
        # Deep downshifts in this checkpoint lose weak onsets at the
        # unshifted level. Interpolate between measured -4 and -7 st
        # settings. Never amplify above the isolated-transition result.
        target += (.030 - target) * min(1., (-4 - pitch) / 3.)
    gain = max(.05 if profile == 'nuomi' else .025, target / reference)
    return base + weight * (min(base, gain) - base)


class ArticulationContour:
    """Track broad frication, brighter consonants and nasal tails at 48 kHz.

    The microphone only supplies energy estimates. Filters run solely on
    decoder samples. The optional right context comes from the existing
    overlap, never from a future block.
    """
    hop = 480
    _history_frames = 10
    _overlap_frames = 4

    def __init__(self):
        self.filters = [(lo // 100, hi // 100, *butter(1, (lo, hi), fs=48000, btype='bandpass'))
                        for lo, hi in ((1100, 3100), (3200, 7600), (300, 1050))]
        # Finish the transition during the current consonant rather than
        # carrying a 10 ms ramp into the following vowel.
        self.window = np.hanning(self.hop)
        self.ramp = np.ones(self.hop)
        self.ramp[:144] = np.sin(np.linspace(0, np.pi / 2, 144)) ** 2
        self.lowpass = butter(1, 2200, fs=48000)
        self.reset()

    def reset(self):
        self.history = [np.zeros(2) for _ in self.filters]
        self.last = [0.] * len(self.filters)
        self.level_history = np.zeros((2, self._history_frames))
        self.low_state = np.zeros(1)
        self.last_gap = self.last_low = self.last_high = 0.

    def _smooth(self, gains, last):
        previous = np.empty_like(gains)
        previous[0], previous[1:] = last, gains[:-1]
        return (previous[:, None] + (gains - previous)[:, None] * self.ramp).ravel()

    def _connected_speech(self, converted, levels, spectrum, active, following):
        """Restore short consonant valleys that the decoder has voiced over."""
        count = min(len(following) // self.hop, self._overlap_frames)
        right = np.asarray(following[:count*self.hop], dtype=np.float64).reshape(count, self.hop)
        if not np.isfinite(right).all():
            self.reset()
            raise ValueError('Nonfinite articulation context')
        # Compare with the previous syllable in each signal independently.
        # A louder target voice by itself should never trigger attenuation.
        joined = np.concatenate((self.level_history, levels), axis=1)
        past = np.lib.stride_tricks.sliding_window_view(
            joined[:, :-1], self._history_frames, axis=1).max(axis=-1)
        self.level_history[:] = joined[:, -self._history_frames:]
        ahead = np.zeros(len(active) + self._overlap_frames)
        ahead[:len(active)] = levels[0]
        ahead[len(active):len(active)+count] = np.sqrt(np.mean(right * right, axis=1))
        rise = np.lib.stride_tricks.sliding_window_view(ahead[1:], self._overlap_frames).max(axis=1)
        # Require a deep valley between two syllables. A sustained fricative,
        # mild tremolo or word-final decay should keep its original dynamics.
        # Keep the silence floor even for a weak consonant.
        presence = np.minimum(1., 4. * active)
        depth, recovery = np.stack((past[0], rise)) / np.maximum(levels[0], .002)
        # RMS ratios: at least 14 dB down, then 12 dB back up. Keep a
        # 6 dB tolerance for the target voice's own syllable dynamics.
        onset = presence * np.clip((depth - 5.) / 2., 0., 1.)
        valley = onset * np.clip((recovery - 4.) / 2., 0., 1.)
        ratio = levels[1] * depth / np.maximum(past[1], .004)
        gap = valley * np.clip((ratio - 2.) * .30, 0., .38)

        # A carried nasal vowel can mask the next unvoiced onset. Remove
        # excess low energy only during diffuse, treble-rich articulation.
        # Use the same bandwidth in both ratios. The content encoder runs
        # at 16 kHz; microphone energy above that band is not comparable.
        speech = spectrum[:, :, 1:77]
        total = np.maximum(speech.sum(axis=-1), (.0015 * self.hop) ** 2 * .1875)
        low = speech[:, :, :10].sum(axis=-1) / total
        air = speech[:, :, 13:].sum(axis=-1) / total
        peak = speech[0].max(axis=-1) / total[0]
        diffuse = np.clip((air[0] - .30) * 3., 0., 1.) * np.clip((.34 - peak) * 6., 0., 1.)
        # Balance by cutting the masking band. Floors keep nearly absent
        # bands from driving large changes; leave small timbre differences.
        balance = np.sqrt(((low[0] + .01) * (air[1] + .02)) /
                          ((low[1] + .01) * (air[0] + .02)))
        friction = valley * diffuse
        cut = friction * np.clip((1. - balance * 1.1) * 1.4, 0., .88)
        tame = friction * np.clip(1. - 1.2 / balance, 0., .26)
        bass, self.low_state = lfilter(*self.lowpass, converted, zi=self.low_state)
        result = -bass * self._smooth(cut, self.last_low)
        result -= (converted - bass) * self._smooth(tame, self.last_high)
        result -= (converted + result) * self._smooth(gap, self.last_gap)
        self.last_low, self.last_gap = float(cut[-1]), float(gap[-1])
        self.last_high = float(tame[-1])
        return result

    def process(self, source, converted, *, following=()):
        n = len(converted)
        if n == 0 or n % self.hop or len(source) != n:
            self.reset()
            return converted
        pair = np.stack((source, converted), dtype=np.float64)
        if not np.isfinite(pair).all():
            self.reset()
            raise ValueError('Nonfinite articulation input')

        chunks = pair.reshape(2, -1, self.hop)
        levels = np.sqrt(np.mean(chunks * chunks, axis=2) + 1.e-12)
        active = np.clip((np.min(levels, axis=0) - .0015) / .005, 0., 1.)
        # Analyse the two signals separately on a 100 Hz grid. Use a
        # tapered window so vowel edges do not masquerade as frication.
        spectrum = np.abs(np.fft.rfft(chunks * self.window)) ** 2
        # Never turn a nearly empty speech band into a strong consonant
        # because the frame contains DC or ultrasonic energy.
        power = np.maximum(spectrum[:, :, 1:90].sum(axis=-1), (.0015 * self.hop) ** 2 * .1875)
        detail = np.zeros(n)
        for k, (lo, hi, b, a) in enumerate(self.filters):
            band, self.history[k] = lfilter(b, a, converted, zi=self.history[k])
            fraction = np.sqrt(spectrum[:, :, lo:hi].sum(axis=-1) / power)
            delta = fraction[0] - fraction[1]
            if lo == 3:  # Nasal tail, boost only.
                gains = .10 * active * np.clip((delta - .04) * 4., 0., 1.)
            else:
                # Shape the two bands independently. Limit excess sibilance
                # without flattening voiced timbre when frication is absent.
                evidence = np.clip((fraction[0] - .10) * 5., 0., 1.)
                change = np.sign(delta) * np.maximum(np.abs(delta) - .025, 0.)
                gains = active * evidence * np.clip(change * 1.6, -.12, .32)
            detail += band * self._smooth(gains, self.last[k])
            self.last[k] = float(gains[-1])
        detail += self._connected_speech(converted, levels, spectrum, active, following)
        # Leave digital silence and peaks unchanged, even across a block edge.
        # A quiet reference or decoder must not inherit the previous
        # phoneme's gain. Bound even the sum of overlapping band peaks.
        detail.reshape(-1, self.hop)[active == 0] = 0.
        detail[converted == 0] = 0.
        np.clip(detail, -.24, .24, out=detail)
        headroom = np.clip((.98 - np.abs(converted)) / .25, 0., 1.)
        return (converted + detail * headroom).astype(np.float32)


class StreamingSpeechSupport:
    """Support short, disproportionate level dips in the converted voice.

    Compare each signal with its own recent voiced level. No microphone
    samples are mixed back, no future audio is requested and absolute gain
    differences between speakers do not trigger correction. The reference
    follows the same SOLA offset as the generated audio.
    """
    frame = 480
    history_frames = 32

    def __init__(self):
        step = np.arange(1, self.frame + 1, dtype=np.float32)
        self.attack = np.exp(-step / (48 * 11))
        self.release = np.exp(-step / (48 * 25))
        self.boundary_release = np.exp(-step / (48 * 5))
        self.reset()

    def reset(self):
        self.history = np.zeros((2, self.history_frames), dtype=np.float64)
        self.boost = 0.

    def process(self, source, converted):
        source, converted = (np.asarray(x, dtype=np.float32) for x in (source, converted))
        if (source.ndim != 1 or source.shape != converted.shape or len(source) % self.frame
                or not np.isfinite(source).all() or not np.isfinite(converted).all()):
            raise ValueError('Expected aligned 10 ms speech frames')
        if not len(source):
            return converted.copy()
        pcm = np.stack((source, converted)).reshape(2, -1, self.frame)
        levels = np.sqrt(np.mean(np.square(pcm, dtype=np.float64), axis=2))
        joined = np.concatenate([self.history, levels], axis=1)
        past = np.lib.stride_tricks.sliding_window_view(joined[:, :-1], self.history_frames, axis=1)
        src_peak, out_peak = np.partition(past, -3, axis=-1)[:, :, -3]
        self.history[:] = joined[:, -self.history_frames:]
        src, out = levels
        # Require a sustained reference and recent decoder output. Don't
        # raise a breath, decoder hiss, a pause, or an already loud vowel.
        support = np.clip((src - .0045) / .003, 0., 1.)
        support *= np.clip((out - .002) / .0016, 0., 1.)
        support *= np.clip((.045 - out) / .030, 0., 1.)
        support *= np.clip((src_peak - .004) / .008, 0., 1.)
        support *= np.clip((out_peak - .008) / .015, 0., 1.)
        discrepancy = src * out_peak / np.maximum(out * src_peak, 1e-10)
        target = np.clip((discrepancy - 1.55) * .60, 0., .90) * support
        output = converted.copy().reshape(-1, self.frame)
        for i, amount in enumerate(target):
            # Eligibility changes the target, never the instantaneous gain.
            # Shorten the release at speech boundaries without hard switching
            # back to unity at the first sample of the next 10 ms frame.
            if out[i] <= .00055:
                self.boost = 0.
                continue
            if amount > self.boost:
                decay = self.attack
            else:
                decay = self.boundary_release if support[i] < .5 else self.release
            gains = float(amount) + (self.boost - float(amount)) * decay
            self.boost = float(gains[-1])
            if gains[0] > 0 or self.boost > 0:
                # Monotone up to the ceiling for every permitted boost.
                headroom = np.maximum(0., 1. - np.abs(output[i]) / .93)
                output[i] *= 1 + gains * headroom
        return output.ravel()


class StreamingLoudnessMatcher:
    """Bounded causal RMS fusion, with state shared across inference blocks.

    A low model envelope must not produce unlimited makeup gain. Quiet frames
    relax toward unity instead of amplifying model hiss and unvoiced breaths.
    This is envelope matching, not a perceptual LUFS normalizer.
    """
    def __init__(self, sample_rate=48000):
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, (int, float)) or not math.isfinite(sample_rate) or sample_rate <= 0:
            raise ValueError('Invalid loudness sample rate')
        self.decay = math.exp(-1. / (sample_rate * .04))
        self.reset()

    def reset(self):
        self.input_energy = self.output_energy = 0.
        self.gain = 1.

    def process(self, source, converted, mix):
        source, converted = np.asarray(source, np.float32), np.asarray(converted, np.float32)
        if (source.ndim != 1 or source.shape != converted.shape
                or not np.isfinite(source).all() or not np.isfinite(converted).all()
                or isinstance(mix, bool) or not isinstance(mix, (int, float)) or not math.isfinite(mix) or not 0 <= mix <= 1):
            raise ValueError('Invalid loudness fusion input')
        if not len(source):
            return converted.copy()
        decay = self.decay
        def envelope(audio, previous):
            result, state = lfilter([1-decay], [1., -decay], audio.astype(np.float64)**2,
                                   zi=[previous * decay])
            return result, float(state[0] / decay)
        original, self.input_energy = envelope(source, self.input_energy)
        generated, self.output_energy = envelope(converted, self.output_energy)
        # At the default mix the target is unity. Keep both history states
        # live for slider changes, including the glide back from a non-unity gain.
        if mix == 1 and self.gain == 1.:
            return converted.copy()
        ratio = np.sqrt(original / np.maximum(generated, 1e-12))
        target = np.clip(ratio, .25, 2.) ** (1-float(mix))
        # At -50 dBFS and below, do not turn a fading model/noise floor up.
        quiet = (original < 1e-5) | (generated < 1e-5)
        target[quiet] = np.minimum(target[quiet], 1.)
        gains, state = lfilter([1-decay], [1., -decay], target, zi=[self.gain * decay])
        self.gain = float(state[0] / decay)
        return (converted * gains).astype(np.float32)


class LookaheadPeakGuard:
    """Linked limiter with a 5 ms lookahead and bounded gain slew.

    A sliding min-plus envelope anticipates peaks. Attack is at most one gain
    unit per lookahead interval; release is slower. No sample clipping or
    per-sample Python loop is needed. The output has an explicit fixed delay.
    """
    def __init__(self, *, ceiling=10**(-1/20), lookahead_ms=5., release_ms=120., sample_rate=48000):
        values = (ceiling, lookahead_ms, release_ms, sample_rate)
        if (any(isinstance(v, bool) or not math.isfinite(v) for v in values)
                or not 0 < ceiling <= 1 or not 0 < lookahead_ms <= 20
                or release_ms <= 0 or sample_rate <= 0):
            raise ValueError('Invalid lookahead guard parameters')
        self.ceiling = float(ceiling)
        self.latency_frames = max(1, round(sample_rate * lookahead_ms / 1000))
        self.lookahead_ms = self.latency_frames * 1000 / sample_rate
        self.attack_step = 1. / self.latency_frames
        self.release_step = 1. / (sample_rate * release_ms / 1000)
        self.reset()

    def reset(self):
        self.pending = None
        self.gain = 1.
        self.reduction_db = 0.
        self.limited_samples = 0

    def process(self, audio):
        from scipy.ndimage import minimum_filter1d
        audio = np.asarray(audio, dtype=np.float32)
        if audio.ndim != 2 or not audio.shape[1] or not np.isfinite(audio).all():
            raise ValueError('Output guard requires finite frames by channels audio')
        if not len(audio):
            return audio.copy()
        if self.pending is None:
            self.pending = np.zeros((self.latency_frames, audio.shape[1]), np.float32)
        if self.pending.shape[1] != audio.shape[1]:
            raise ValueError('Channel changes require an output guard reset')
        joined = np.concatenate((self.pending, audio))
        count = len(audio)
        peak = np.max(np.abs(joined), axis=1).astype(np.float64)
        required = np.minimum(1., self.ceiling / np.maximum(peak, 1e-12))
        positions = np.arange(len(joined), dtype=np.float64) * self.attack_step
        window = self.latency_frames + 1
        bound = minimum_filter1d(required + positions, size=window,
            origin=-(window // 2), mode='constant', cval=np.inf)[:count] - positions[:count]
        np.clip(bound, 0., 1., out=bound)
        ramp = np.arange(1, count+1, dtype=np.float64) * self.release_step
        gains = np.minimum.accumulate(np.minimum(bound-ramp, self.gain)) + ramp
        np.clip(gains, 0., 1., out=gains)
        result = (joined[:count] * gains[:, None]).astype(np.float32)
        self.pending = joined[count:].copy()
        self.gain = float(gains[-1])
        self.reduction_db = float(-20 * np.log10(max(float(gains.min()), 1e-12)))
        self.limited_samples = int(np.count_nonzero(gains < 1-1e-6))
        return result


class OutputLevelProcessor:
    """Smooth user volume before one common limiter for all local outputs."""
    def __init__(self, gain_db=0., sample_rate=48000):
        self.sample_rate = sample_rate
        self.guard = LookaheadPeakGuard(sample_rate=sample_rate)
        self.set_gain_db(gain_db)
        self.reset()

    def set_gain_db(self, value):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not -18 <= value <= 6):
            raise ValueError('输出音量应在 -18 到 +6 dB 之间')
        self.gain_db = float(value)

    def reset(self):
        self.guard.reset()
        self.current_gain = 10**(self.gain_db / 20)
        self.limited_samples_total = self.input_full_scale_total = 0
        self._clear_window()

    def _clear_window(self):
        self.input_peak = self.pre_guard_peak = self.output_peak = self.reduction_db = 0.
        self.input_full_scale_samples = 0

    def process(self, audio, *, input_audio=None):
        audio = np.asarray(audio, np.float32)
        if audio.ndim != 2 or not audio.shape[1] or not np.isfinite(audio).all():
            raise ValueError('Invalid output audio')
        if not len(audio):
            return audio.copy()
        if input_audio is not None:
            source = np.asarray(input_audio, np.float32)
            if not np.isfinite(source).all():
                raise ValueError('Invalid microphone audio')
            peak = float(np.max(np.abs(source))) if source.size else 0.
            near_full_scale = int(np.count_nonzero(np.abs(source) >= .999))
            self.input_peak = max(self.input_peak, peak)
            self.input_full_scale_samples += near_full_scale
            self.input_full_scale_total += near_full_scale
        target = 10**(self.gain_db / 20)
        if self.current_gain == target:
            adjusted = audio * target
        else:
            positions = np.arange(1, len(audio)+1, dtype=np.float64)
            gains = target + (self.current_gain-target) * np.exp(-positions / (self.sample_rate * .03))
            self.current_gain = float(gains[-1])
            adjusted = (audio * gains[:, None]).astype(np.float32)
        self.pre_guard_peak = max(self.pre_guard_peak, float(np.max(np.abs(adjusted))))
        result = self.guard.process(adjusted)
        self.output_peak = max(self.output_peak, float(np.max(np.abs(result))))
        self.reduction_db = max(self.reduction_db, self.guard.reduction_db)
        self.limited_samples_total += self.guard.limited_samples
        return result

    def snapshot(self, *, reset_window=False):
        result = dict(input_peak=self.input_peak, pre_guard_peak=self.pre_guard_peak,
            output_peak=self.output_peak, limiter_reduction_db=round(self.reduction_db, 2),
            input_near_full_scale_samples=self.input_full_scale_samples,
            input_near_full_scale_total=self.input_full_scale_total,
            limited_samples_total=self.limited_samples_total, output_gain_db=self.gain_db,
            lookahead_ms=self.guard.lookahead_ms)
        if reset_window:
            self._clear_window()
        return result


class OutputPeakGuard:
    """Linked stereo gain: instant attenuation, 80 ms linear recovery, no delay."""
    def __init__(self, ceiling=.98, release_ms=80., sample_rate=48000):
        if not (0 < ceiling <= 1 and math.isfinite(release_ms) and release_ms > 0 and sample_rate > 0):
            raise ValueError('Invalid output guard parameters')
        self.ceiling = ceiling
        self.step = 1. / (release_ms * sample_rate / 1000)
        self.reset()

    def reset(self):
        self.gain = 1.
        self.reduction_db = 0.

    def process(self, audio):
        audio = np.asarray(audio, dtype=np.float32)
        if audio.ndim != 2 or not np.isfinite(audio).all():
            raise ValueError('Output guard requires finite frames by channels audio')
        if not len(audio):
            return audio.copy()
        peak = np.max(np.abs(audio), axis=1).astype(np.float64)
        required = np.minimum(1., self.ceiling / np.maximum(peak, 1e-12))
        ramp = np.arange(1, len(audio) + 1, dtype=np.float64) * self.step
        # Equivalent to gain[n] = min(required[n], gain[n-1] + step).
        gains = np.minimum.accumulate(np.minimum(required - ramp, self.gain)) + ramp
        gains = np.minimum(gains, 1.)
        self.gain = float(gains[-1])
        self.reduction_db = float(-20 * np.log10(max(float(gains.min()), 1e-12)))
        return (audio * gains[:, None]).astype(np.float32)


def window_energies(audio, frames):
    """O(N) window energies with float64 accumulation, matching valid slicing."""
    power = np.square(np.asarray(audio, np.float64))
    prefix = np.empty(len(power) + 1, np.float64)
    prefix[0] = 0.
    np.cumsum(power, out=prefix[1:])
    return np.maximum(0., prefix[frames:] - prefix[:-frames])


def overlap_alignment(audio, overlap, minimum_similarity=.2):
    """Reject near-silent/unrelated matches instead of shifting on noise."""
    audio, overlap = np.asarray(audio, dtype=np.float32), np.asarray(overlap, dtype=np.float32)
    if audio.ndim != 1 or overlap.ndim != 1 or not len(overlap) or len(audio) < len(overlap):
        raise ValueError('Invalid overlap search shape')
    if not np.isfinite(audio).all() or not np.isfinite(overlap).all():
        raise ValueError('Nonfinite overlap audio')
    energy = float(np.dot(overlap, overlap))
    if energy / len(overlap) < 1e-10:
        return 0, 0.
    numerator = correlate(audio, overlap, mode='valid', method='direct')
    candidate_energy = window_energies(audio, len(overlap))
    scores = numerator / np.sqrt(np.maximum(candidate_energy * energy, 1e-20))
    scores[candidate_energy / len(overlap) < 1e-10] = 0
    offset = int(np.argmax(scores))
    score = float(np.clip(scores[offset], -1, 1))
    return (offset if score >= minimum_similarity else 0), score
