"""Optional local enrollment, speaker verification and streaming extraction.

The separator uses the fixed ONNX v2 interface of VoxLock (Arbaz Siddiqui,
Apache-2.0) with the crowd6 v2 multilingual weights. See THIRD_PARTY_NOTICES.
A fresh session always starts with a specific enrolled speaker. No automatic
speaker tracking or fallback to an unprocessed microphone.
"""
from __future__ import annotations

import math
import time
import numpy as np

from .domain import user_root
from .speaker_assets import VERIFIER, checked, ort_runtime
from .speaker_profile import FILTER_MODES, SpeakerProfile

SHAPES = {'speaker': (192,), 'phrase': (192,), 'enroll_n': (257, 376),
          'k': (32, 2, 64, 298), 'v': (32, 2, 298, 64)}
_VERSION = b'voxmod-crowd6-campplus-v1\x00'
_WINDOW = np.arange(512, dtype=np.float64)
WINDOW_SQUARED = np.square(.5 - .5 * np.cos(2*np.pi*_WINDOW/512)).astype(np.float32)
_VOICE_WINDOW = np.hanning(320).astype(np.float32)
_FORMAT_ERROR = '声纹特征缺失或已损坏。请重新录入。'


def _check(features):
    if set(features) != set(SHAPES):
        raise ValueError(_FORMAT_ERROR)
    for name, shape in SHAPES.items():
        x = features[name]
        if (not isinstance(x, np.ndarray) or x.dtype != np.float32 or x.shape != shape
                or not np.isfinite(x).all() or not x.any()):
            raise ValueError(_FORMAT_ERROR)
    for name in ('speaker', 'phrase'):
        v = features[name]
        if abs(float(v @ v) - 1.) > .001:
            raise ValueError(_FORMAT_ERROR)


def serialize(features):
    _check(features)
    return _VERSION + b''.join(features[name].tobytes() for name in SHAPES)


def deserialize(payload):
    if not payload.startswith(_VERSION) or len(payload) != len(_VERSION)+4*sum(map(math.prod, SHAPES.values())):
        raise ValueError(_FORMAT_ERROR)
    result, offset = {}, len(_VERSION)
    for name, shape in SHAPES.items():
        count = math.prod(shape)
        result[name] = np.frombuffer(payload, np.float32, count=count, offset=offset).reshape(shape).copy()
        offset += count * 4
    _check(result)
    return result


def load_models(device, *, enroll=False):
    from .speaker_encoder import SpeakerEncoder
    ort = ort_runtime()
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 3
    opts.inter_op_num_threads = 1
    opts.add_session_config_entry('session.intra_op.allow_spinning', '0')
    data = checked('enroll.onnx' if enroll else 'chunk_int8.onnx')
    graph = ort.InferenceSession(data, opts, providers=['CPUExecutionProvider'])
    return graph, SpeakerEncoder(checked(VERIFIER))


def select_sample(audio, speech_probabilities):
    """Find a continuous 3 s excerpt with speech throughout, not just one loud peak."""
    x = np.asarray(audio, dtype=np.float32)
    p = np.asarray(speech_probabilities, dtype=np.float32)
    if (x.ndim != 1 or x.size % 160 or not 80000 <= x.size <= 160000
            or p.shape != (x.size//160,) or not np.isfinite(x).all() or not np.isfinite(p).all()):
        raise ValueError('录入中断。请使用同一支麦克风完整读完提示。')
    if np.mean(np.abs(x) > .985) > .002:
        raise ValueError('声音过大，有削波。请远离麦克风一点再试。')
    frames = x.reshape(-1, 160)
    rms = np.std(frames, axis=1)
    active = (p > .34) & (rms > .0012)
    if active.sum() < 360 or np.percentile(rms, 90) < .003:
        raise ValueError('清晰说话时间不足。请靠近麦克风，保持正常音量读满 9 秒。')
    # Reward coverage with capped level evidence. Penalize gaps and very loud peaks.
    weights = active * (.8 + .2 * np.minimum(rms/.025, 1.))
    windows = np.convolve(weights, np.ones(300), mode='valid')
    start = int(np.argmax(windows))
    if active[start:start+300].sum() < 165:
        raise ValueError('录音中停顿较多，请在安静环境下连贯说话。')
    return x[start*160:(start+300)*160].copy()


def create_features(audio, speech_probabilities, graph, encoder):
    sample = select_sample(audio, speech_probabilities)
    x = np.asarray(audio, np.float32)
    # A speaker change halfway through enrollment can teach the filter to
    # retain a bystander. Require agreement between independent portions.
    middle = len(x)//2
    left = encoder.encode(x[:middle])
    right = encoder.encode(x[middle:])
    if float(left @ right) < .45:
        raise ValueError('前后两段声音差异较大。请确保只有你一人说话，再录一次。')
    # Match both a full reading and the short utterances used in a game.
    # Exclude quiet chunks. Do not retain individual phrase embeddings.
    chunks = x[:len(x)//6400*6400].reshape(-1,6400)
    levels = np.std(chunks, axis=1)
    voiced = chunks[levels > max(.0015, float(np.percentile(levels, 80)) * .15)]
    if len(voiced) < 5:
        raise ValueError('清晰语音较少，请用正常音量完整读完提示。')
    short = np.mean([encoder.encode(part) for part in voiced], axis=0)
    voice = {'speaker': encoder.encode(x), 'phrase': short/max(np.linalg.norm(short), 1.e-7)}
    tensors = graph.run(['enroll_n', 'k', 'v'], {'enroll': sample[None]})
    voice.update(zip(('enroll_n','k','v'), tensors, strict=True))
    _check(voice)
    return voice


def _mono(x):
    x = np.asarray(x, dtype=np.float32)
    if x.ndim != 1 or not 256 < len(x) <= 8000 or not np.isfinite(x).all():
        raise ValueError('说话人分离收到无效音频，已停止。')
    return x


class Separator:
    """Causal 512 point STFT, 128 sample hops, explicit recurrent state.

    A 32 ms initial reserve covers all block alignments (24 ms analysis
    plus up to one partial hop). Only finalized samples are returned.
    """
    delay = 512

    def __init__(self, net, features, alternate=None):
        self.net = net
        self.references = [{name: reading[name] for name in ('enroll_n', 'k', 'v')}
                           for reading in (features, alternate) if reading is not None]
        self.reset()

    def reset(self):
        self.reference = 0
        self.condition = self.references[0]
        self.switch_votes = 0
        self.h = np.zeros((6, 32, 256), dtype=np.float32)
        self.c = np.zeros_like(self.h)
        self.quiet_frames = 0
        self.buffer = None
        self.ola = np.zeros(384, np.float32)
        self.weight = np.zeros_like(self.ola)
        self.ready = np.zeros(self.delay, np.float32)

    def prefer(self, scores):
        """Change only conditioning, never flush the waveform or recurrent clock."""
        other = 1 - self.reference
        if scores is None or scores[other] < .43 or scores[other] < scores[self.reference]+.045:
            self.switch_votes = 0
            return
        self.switch_votes += 1
        if self.switch_votes >= 2:
            self.reference = other
            self.condition = self.references[other]
            self.switch_votes = 0

    def process(self, samples):
        x = _mono(samples)
        # After a quiet turn boundary, avoid carrying a previous bystander's
        # recurrent state into the next utterance. Never reset the sample
        # clock, filter, pending frames or overlap-add buffers here.
        levels = np.std(x[:len(x)//160*160].reshape(-1,160), axis=1)
        for quiet in levels < .002:
            self.quiet_frames = self.quiet_frames+1 if quiet else 0
            if self.quiet_frames == 19:
                self.h.fill(0.)
                self.c.fill(0.)
        initial = self.buffer is None
        prefix = x[1:257][::-1] if initial else self.buffer
        buf = np.concatenate((prefix, x))
        count = 1 + (len(buf)-512)//128
        done = count * 128
        self.buffer = buf[done:].copy()
        frames, h, c = self.net.run(None, dict(self.condition,
            wav=buf[None, :done+384], h=self.h, c=self.c))
        if (frames.shape != (1, count, 512) or h.shape != self.h.shape or c.shape != self.c.shape
                or not all(np.isfinite(a).all() and a.dtype == np.float32 for a in (frames, h, c))):
            raise ValueError('说话人分离结果无效，已停止。')
        self.h, self.c = h, c
        summed = np.zeros(done+384, np.float32)
        weights = np.zeros_like(summed)
        summed[:384], weights[:384] = self.ola, self.weight
        for i, frame in enumerate(frames[0]):
            sl = slice(128*i, 128*i+512)
            summed[sl] += frame
            weights[sl] += WINDOW_SQUARED
        self.ola, self.weight = summed[done:].copy(), weights[done:].copy()
        # crowd6-v2's output scale is approximately -1 for single speech.
        take = slice(256 if initial else 0, done)
        finalized = -summed[take] / np.maximum(weights[take], 1e-9)
        available = np.concatenate((self.ready, finalized))
        if not 0 <= len(available)-len(x) <= 128:
            raise RuntimeError('说话人分离时间对齐失败。')
        self.ready = available[len(x):].copy()
        return available[:len(x)]


class RateAdapter:
    """48/16 kHz continuous polyphase-rate FIR conversion with fixed sample counts."""
    def __init__(self):
        from scipy.signal import firwin, lfilter
        self.taps = firwin(73, 7800, fs=48000, window=('kaiser', 7.5)).astype(np.float32)
        self.filter = lfilter
        self.reset()

    def reset(self):
        self.history_in = np.zeros(72, np.float32)
        self.history_out = np.zeros(72, np.float32)

    def down(self, samples):
        if len(samples) % 3:
            raise ValueError('输入块与 16 kHz 声纹采样率不匹配。')
        filtered, self.history_in = self.filter(self.taps, np.ones(1,np.float32), samples,
                                               zi=self.history_in)
        return filtered[::3].copy()

    def up(self, samples):
        source = np.zeros(3*len(samples), np.float32)
        source[::3] = samples
        filtered, self.history_out = self.filter(self.taps*3, np.ones(1,np.float32), source,
                                                zi=self.history_out)
        return filtered


class IdentityGate:
    """Separate admission/retention decisions to avoid flutter within a word."""
    enter = .42
    strong = .52

    def __init__(self):
        self.reset()

    def reset(self):
        self.active = False
        self.uncertain = 0.
        self.rejected = 0.
        self.previous = 0.
        self.recent_peak = 0.

    def observe(self, score, ratio, seconds, *, recent=None, context=None):
        if (not math.isfinite(score) or not math.isfinite(ratio)
                or recent is not None and not math.isfinite(recent)
                or context is not None and not math.isfinite(context)):
            raise ValueError('声纹核对失败，已停止。')
        consistent = recent is None or recent >= .16 or score >= self.strong
        if not self.active:
            # One similar syllable late in a rejected turn is a poor signal
            # for reopening. Two matching decisions, a clear identification
            # or a fresh turn can open without holding the entire sentence.
            previous_required = self.enter if self.rejected < 1.5 else .44
            confirmed = (self.rejected < .72 or score >= .49
                         or (self.previous >= previous_required and recent is not None and recent >= .22))
            # With overlapping voices the current syllable can be ambiguous.
            # Only use earlier evidence when the current and recent checks
            # still support it. Never extend an existing hold on this basis.
            # A deeply attenuated syllable needs stronger identification
            # at both scales. A single reading never supplies such context
            # for a weak extraction.
            corroborated = (context is not None and score >= .30 and recent is not None
                            and (ratio >= .31 and context >= .47 and recent >= .18
                                 or ratio >= .16 and context >= .51 and recent >= .22))
            self.active = corroborated or (confirmed and consistent and score >= self.enter
                                           and ratio >= (.18 if score >= .55 else .31))
            self.uncertain = 0.
        elif (recent is not None and recent < .25 and ratio >= .60
              and score < .48 and self.recent_peak - score > .17):
            # A different voice can start before the previous one pauses.
            # If loud speech persists but both identity windows disagree
            # with the last confident match, don't carry the old hold over.
            self.active = False
        elif score >= .30 and ratio >= (.12 if score >= .41 else .18) and consistent:
            self.uncertain = 0.
        else:
            self.uncertain += seconds
            changed = recent is not None and recent < .12 and score < .47
            if self.uncertain > .205 or ratio < .055 or changed:
                self.active = False
        self.previous = score
        self.recent_peak = max(score, self.recent_peak - seconds*.10) if self.active else 0.
        self.rejected = 0. if self.active or ratio < .055 else self.rejected + seconds
        return self.active


class ContinuityGate:
    """Prefer complete phrases over isolated per-block identity decisions."""
    floor = .06
    hold_seconds = 1.10

    def __init__(self):
        self.reset()

    def reset(self):
        self.hold = self.age = self.previous = self.onset = 0.

    def observe(self, score, seconds, *, overlap=False):
        if not math.isfinite(score):
            raise ValueError('声纹核对失败，已停止。')
        # A short callout has less context. Once a voice has been rejected
        # for a while, require stronger evidence before admitting it again.
        # Decide for the centre of each block. Using its end cuts off a
        # partly covered opening syllable on the 200 ms library path.
        centre = self.age + .5*seconds
        entered = (score >= .59 or centre < .72 and score >= .53
                   or min(score, self.previous) >= (.38 if overlap else .545))
        if entered or self.hold > 0 and score >= (.29 if overlap else .43):
            self.hold = self.hold_seconds
        else:
            self.hold = max(0., self.hold - seconds)
        self.previous = score
        self.age += seconds
        if self.hold > 0:
            return 1.
        # Give a new turn some headroom while accumulating the first vowel.
        # A sustained non-match remains attenuated even in continuity mode.
        provisional = self.floor
        if centre <= .72:
            provisional = .26 + min(.44, .92*max(0., score))
        elif centre < 1.0 and score >= .18:
            provisional = .40
        # As the longer evidence window fills, let a plausible match build
        # gradually. Very weak or persistently low scores lose this support.
        if centre < .36:
            self.onset = max(self.onset, score)
        if .72 < centre < 1.8 and score > self.onset + .06:
            lower = .18 + .25*(centre-.72)
            provisional = max(provisional, min(.46, self.floor + 4.*(score-lower)))
        if overlap:
            return max(provisional, min(.78, (score-.17)*3.3))
        return max(provisional, self.floor + min(.50, max(0., score - .45) * 5.))


class ReadingMatcher:
    """Compare a single embedding to both readings of the same speaker."""
    def __init__(self, encoder, first, second):
        self.encoder = encoder
        self.full = np.stack([f['speaker'] for f in (first, second)])
        self.short = .4*self.full + .6*np.stack([f['phrase'] for f in (first, second)])
        self.evidence = None

    def _compare(self, x, targets):
        scores = targets @ self.encoder.encode(x)
        if not np.isfinite(scores).all():
            raise ValueError('声纹核对失败，已停止。')
        best = float(scores.max())
        # Strict mode may also inspect the last syllable. Let one reliable
        # observation per block influence separation, never a short fragment.
        if len(x) >= 6400 and (self.evidence is None or best > self.evidence.max()):
            self.evidence = scores
        return best

    def __call__(self, x):
        return self._compare(x, self.short)

    def long(self, x):
        return self._compare(x, self.full)


def _soft_voicing(samples, quiet_power):
    """Keep quiet voiced syllables eligible for verification, never admit on level alone."""
    frames = samples[:len(samples)//160*160].reshape(-1,160)
    result = np.zeros(len(frames), dtype=bool)
    if len(frames) < 2:
        return result
    windows = np.lib.stride_tricks.sliding_window_view(frames.ravel(),320)[::160]
    power = np.mean(windows*windows,axis=1)
    check = np.flatnonzero((power >= .00018**2) & (power <= quiet_power*2))
    if not len(check):
        return result
    # A concentrated harmonic in a 20 ms frame is unlike steady broadband
    # noise. The normal identity check still handles all candidate speech.
    frames = windows[check]
    tapered = (frames-frames.mean(axis=1, keepdims=True))*_VOICE_WINDOW
    spec = np.abs(np.fft.rfft(tapered,axis=1))**2
    voiced = check[spec[:,2:34].max(axis=1) > .24*spec.sum(axis=1)]
    result[voiced] = result[voiced+1] = True
    return result


class SpeakerFocus:
    """Serial, per-session post-extraction identity and continuity check."""
    lookahead = 1920
    history_size = 12800
    recent_size = 5760
    context_size = 21120
    long_context_size = 28800  # 1.8 seconds of past evidence, no extra lookahead

    def __init__(self, separator, score, *, mode='strict', long_score=None):
        self.separator, self.score = separator, score
        self.long_score = long_score
        self.gate = IdentityGate()
        self.continuity = ContinuityGate()
        self.set_mode(mode)
        # X-VC already supplies 16 kHz. Loading SciPy/OpenBLAS after its
        # blocking stdin control reader starts can stall Windows DLL loading.
        self.adapter = None
        self.reset()

    def set_mode(self, mode):
        if mode not in FILTER_MODES:
            raise ValueError('无效的声纹过滤方式。')
        if mode != getattr(self, 'mode', None):
            self.mode = mode
            # Keep staged samples, STFT and resampler clocks. Only past
            # identity decisions belong to the previous filter setting.
            self._reset_evidence()

    def _reset_evidence(self):
        if isinstance(self.score, ReadingMatcher):
            self.score.evidence = None
            self.separator.switch_votes = 0
        self.gate.reset()
        self.continuity.reset()
        self.pending_boundary = False
        self.history = np.empty(0, np.float32)
        self.mic_history = np.empty(0, np.float32)
        self.blend = 0.
        self.audible_for = self.passed_for = 0

    def reset(self):
        if self.adapter is not None:
            self.adapter.reset()
        self.separator.reset()
        self._reset_evidence()
        self.blocks = self.attenuated = self.reduced = 0
        self.last_ms = 0.
        self.raw = np.zeros(self.separator.delay+self.lookahead, np.float32)
        self.extracted = np.zeros(self.lookahead, np.float32)
        self.gain = 0.
        self.mask = np.empty(0, np.float32)

    def _add_evidence(self, separated):
        limit = self.long_context_size if isinstance(self.score, ReadingMatcher) else self.context_size
        history = np.concatenate((self.history, separated))[-limit:]
        # Ignore the previous voice after a phrase boundary. Leave 20 ms of
        # quiet context. Defer closing until the boundary reaches the staged
        # output so a final consonant still has its original authorization.
        frames = history[:len(history)//160*160].reshape(-1,160)
        if len(frames) >= 18:
            quiet = np.mean(frames*frames, axis=1) < .00085**2
            gaps = np.flatnonzero(np.convolve(quiet, np.ones(18, np.int8), 'valid') == 18)
            if gaps.size:
                history = history[(int(gaps[-1])+16)*160:]
                self.pending_boundary = True
        if self.pending_boundary and len(history) >= self.lookahead:
            self.gate.reset()
            self.pending_boundary = False
        self.history = history.copy()

    def _continuous(self, separated, aligned, speech, original, ratio, input_energy):
        # Use the actual microphone timeline for phrase boundaries. A brief
        # gap created by extraction is not evidence that the speaker changed.
        n = len(speech)
        mic = np.concatenate((self.mic_history, aligned))[-self.long_context_size:]
        history = np.concatenate((self.history, separated))[-self.long_context_size:]
        frames = mic[:len(mic)//160*160].reshape(-1, 160)
        powers = np.mean(frames*frames, axis=1)
        # Estimate a conservative local noise floor from 10 ms frames. A
        # stationary fan need not reach digital silence between speakers.
        # Cap it so a long voiced vowel cannot become its own noise floor.
        k = len(powers)//10
        background = float(np.partition(powers, k)[k])
        quiet_power = min(.0035**2, max(.00085**2, 2.25*background))
        if len(frames) >= 28:
            quiet = powers < quiet_power
            gaps = np.flatnonzero(np.convolve(quiet, np.ones(28, np.int8), 'valid') == 28)
            if gaps.size:
                quiet &= ~_soft_voicing(mic, quiet_power)
                gaps = np.flatnonzero(np.convolve(quiet, np.ones(28, np.int8), 'valid') == 28)
            if gaps.size:
                start = (int(gaps[-1])+26)*160
                mic, history = mic[start:], history[start:]
                self.continuity.reset()
        # Sustained low background sound can consume the entire onset grace
        # period before speech arrives. A clear rise against a weak non-match
        # gets a fresh verification window, never direct admission. Preserve
        # confirmed speech and the staged audio, including its consonants.
        hop = n // 160
        if (self.continuity.age >= .72 and not self.continuity.hold
                and self.continuity.previous < .28 and len(powers) >= hop + 36):
            prior = float(np.mean(powers[-hop-36:-hop]))
            if prior < .009**2 and np.mean(powers[-hop:]) > 25*max(prior, .00055**2):
                keep = n + 1600
                mic, history = mic[-keep:], history[-keep:]
                self.continuity.reset()
        self.mic_history, self.history = mic.copy(), history.copy()
        audible = input_energy >= n * (.00055**2 if self.continuity.hold > 0 else quiet_power)
        if not audible and input_energy >= n * .00015**2:
            audible = np.count_nonzero(_soft_voicing(original, quiet_power)) >= 3
        score = 0.
        overlap = False
        if audible and len(history) >= self.lookahead:
            # With simultaneous speech, the separator can suppress part of
            # the enrolled voice. Check a second, aligned window in memory.
            verify = self.long_score if self.long_score and len(history) >= 16000 else self.score
            if ratio > .055:
                score = float(verify(history))
            # A separator can change one consonant even for a single voice.
            # Only sustained divergence over a wider interval is useful here.
            a, b = mic[-16000:], history[-16000:]
            power_a, power_b = float(a @ a), float(b @ b)
            similarity = float(a @ b) / max(1.e-10, math.sqrt(power_a * power_b))
            overlap = similarity < .97 or power_b < .50*power_a
            if overlap and score < .56:
                alternate = float(verify(mic))
                if not math.isfinite(alternate):
                    raise ValueError('声纹核对失败，已停止。')
                score = max(score, alternate)
        goal = (self.continuity.observe(score, n/16000., overlap=overlap)
                if audible or self.continuity.hold > 0 else 0.)
        # Keep the converter's pitch/context continuous. Apply this envelope
        # just once, to the matching converted samples in both engines.
        self.mask = np.full(n, goal, np.float32)
        if self.gain != goal:
            if goal < self.gain and audible:
                t = np.arange(1, n+1, dtype=np.float32)
                # Let a confirmed voice trail off gently. Only a consistently
                # different voice at the start of a turn is ducked quickly.
                release = 800. if self.gain <= .46 and score < .12 else 4000.
                self.mask[:] = goal + (self.gain-goal)*np.exp(-t/release)
            else:
                count = min(n, 192 if audible and self.gain < .01 else 1280)
                self.mask[:count] = np.linspace(self.gain, goal, count, dtype=np.float32)
        self.gain = float(self.mask[-1])
        # Restore a limited amount of the aligned residual before conversion
        # to retain weak consonants. It never goes to headphones/Feed directly.
        blend = .54 * max(0., 1. - ratio/.55) if goal == 1. else 0.
        mix = np.linspace(self.blend, blend, n, dtype=np.float32)
        self.blend = blend
        self.reduced += int(audible and goal < 1.)
        return speech + mix*(original-speech), goal, audible

    def process16(self, samples):
        x = _mono(samples)
        started = time.perf_counter()
        separated = self.separator.process(x)
        raw = np.concatenate((self.raw, x))
        buffered = np.concatenate((self.extracted, separated))
        self.raw = raw[len(x):].copy()
        self.extracted = buffered[len(x):].copy()
        speech = buffered[:len(x)]
        original = raw[:len(x)]
        energy = float(speech @ speech)
        input_energy = max(1.e-10, float(original @ original))
        ratio = math.sqrt(energy / input_energy)
        if energy < len(x) * (.00018 if self.mode == 'continuous' else .00055)**2:
            ratio = 0.
        if self.mode == 'continuous':
            aligned = raw[self.lookahead:self.lookahead+len(x)]
            result, goal, audible = self._continuous(separated, aligned, speech, original, ratio, input_energy)
        else:
            self._add_evidence(separated)
            result, goal = self._strict(speech, original, energy, input_energy, ratio)
            audible = input_energy >= len(x) * .002**2
        if isinstance(self.score, ReadingMatcher):
            self.separator.prefer(self.score.evidence)
            self.score.evidence = None
        self.blocks += 1
        self.attenuated += int(goal == 0.)
        # Health reports are sampled about twice a second. Retain a short
        # indication so a brief callout between reports is still visible.
        self.audible_for = 9600 if audible else max(0, self.audible_for - len(x))
        self.passed_for = 9600 if audible and goal == 1. else max(0, self.passed_for - len(x))
        self.last_ms = (time.perf_counter() - started)*1000
        return result

    def _strict(self, speech, original, energy, input_energy, ratio):
        # Strict admission uses only already-separated speech for identity.
        score, recent, context = 0., None, None
        if len(self.history) >= 1920 and ratio > .055:
            score = float(self.score(self.history[-self.history_size:]))
            # A dual reading can also select the other reference using up to
            # 1.8 s of past separated speech. No additional capture delay or
            # identity checks on the raw microphone.
            if (not self.gate.active and score < .49 and ratio >= .16
                    and len(self.history) > self.history_size):
                similarity = float(speech @ original) / math.sqrt(energy * input_energy)
                if isinstance(self.score, ReadingMatcher) and len(self.history) >= 16000:
                    # A short regional phrase can differ markedly from the
                    # reference. Require a strong full-reading match for a
                    # near-copy, plus the independent recent syllable below.
                    full = float(self.long_score(self.history))
                    if score >= .30 and similarity > .25 and (similarity <= .97 or full >= .50):
                        context = full
                elif .30 <= score and .31 <= ratio < 1.15 and .40 < similarity <= .97:
                    context = float(self.score(self.history))
            # Detect back-to-back turns without paying for a second inference
            # on silence or already-confident single-speaker speech.
            if ((self.gate.active or score >= self.gate.enter or context is not None)
                    and score < self.gate.strong and len(self.history) > self.recent_size):
                recent = float(self.score(self.history[-self.recent_size:]))
        keep = self.gate.observe(score, ratio, len(speech)/16000., recent=recent, context=context)
        goal = float(keep)
        self.mask = np.full(len(speech), goal, np.float32)
        if goal != self.gain:
            count = min(len(speech), 160 if keep else 320)
            self.mask[:count] = np.linspace(self.gain, goal, count, dtype=np.float32)
        self.gain = goal
        return speech * self.mask, goal

    def process48(self, samples):
        if self.adapter is None:
            self.adapter = RateAdapter()
        filtered = self.process16(self.adapter.down(samples))
        self.mask = np.repeat(self.mask, 3)
        return self.adapter.up(filtered)

    def snapshot(self):
        # Do not transmit the waveform, embeddings or match scores to the GUI.
        filtered = 'reduced' if self.mode == 'continuous' else 'muted'
        return dict(enabled=True, mode=self.mode, blocks=self.blocks, muted_blocks=self.attenuated,
                    readings=2 if isinstance(self.score, ReadingMatcher) else 1,
                    reduced_blocks=self.reduced,
                    activity='passed' if self.passed_for else filtered if self.audible_for else 'quiet',
                    processing_ms=round(self.last_ms, 2),
                    buffer_ms=(self.separator.delay + self.lookahead)/16
                        + (1.5 if self.adapter is not None else 0.))


class FocusHops:
    """Group variable SoXR chunks, retaining one mask for each real X-VC hop."""
    hop = 1920

    def __init__(self, focus):
        from collections import deque
        self.focus = focus
        self.pending = np.empty(0, np.float32)
        self.masks = deque()

    def push(self, chunk):
        self.pending = np.concatenate((self.pending, chunk))
        if len(self.pending) < self.hop:
            return np.empty(0, np.float32)
        if len(self.pending) >= 2*self.hop or len(self.masks) >= 2:
            raise RuntimeError('说话人分离音频积压，已停止。')
        result = self.focus.process16(self.pending[:self.hop])
        self.pending = self.pending[self.hop:].copy()
        self.masks.append(self.focus.mask.copy())
        return result

    def protect(self, output):
        if not self.masks or output.shape != (self.hop,):
            raise RuntimeError('说话人分离时间对齐失败，已停止。')
        return output * self.masks.popleft()


def create_focus(features, net, encoder, *, mode='strict', alternate=None):
    _check(features)
    if alternate is not None:
        _check(alternate)
        matcher = ReadingMatcher(encoder, features, alternate)
        return SpeakerFocus(Separator(net, features, alternate), matcher,
                            mode=mode, long_score=matcher.long)
    target = .4*features['speaker'] + .6*features['phrase']
    return SpeakerFocus(Separator(net, features), lambda x: encoder.encode(x) @ target,
                        mode=mode, long_score=lambda x: encoder.encode(x) @ features['speaker'])


def open_focus(enabled, device):
    if type(enabled) is not bool:
        raise ValueError('声纹参数无效。')
    if not enabled:
        return None
    profile = SpeakerProfile(user_root())
    readings = [deserialize(data) for data in profile.samples().values()]
    graph, encoder = load_models(device)
    # A quiet microphone will skip verification during normal warm-up.
    # Force native kernels to initialize before capturing the first word.
    encoder.encode(.02*np.sin(np.arange(SpeakerFocus.long_context_size, dtype=np.float32)*.11))
    return create_focus(readings[0], graph, encoder, mode=profile.mode(),
                        alternate=readings[1] if len(readings) > 1 else None)
