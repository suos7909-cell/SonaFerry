"""Optional input cleanup for the internal test worker, before voice conversion.

The optional JING path reconstructs the user's authorized legacy DSP around
the existing RNNoise pass. It does not host VSTs or open audio devices.
"""
from dataclasses import asdict, dataclass, replace
import json
import math


@dataclass(frozen=True)
class NoiseRackConfig:
    enabled: bool = False
    threshold_db: float = -55.0
    mode: str = 'soft_gate'
    strength: float = 25.0
    noise_profile: tuple | None = None
    output_guard: bool = True
    profile_version: int = 2

    @classmethod
    def parse(cls, value=None):
        if value is None:
            return cls()
        if not isinstance(value, dict) or set(value) - {'enabled', 'threshold_db', 'mode', 'strength', 'noise_profile', 'output_guard', 'profile_version'}:
            raise ValueError('环境降噪配置无效')
        value = dict(value)
        legacy_profile = value.get('profile_version', 1) == 1
        if type(value.get('profile_version', 1)) is not int or value.get('profile_version', 1) not in (1, 2):
            raise ValueError('底噪参数版本无效')
        result = cls(**value)
        if (type(result.enabled) is not bool or isinstance(result.threshold_db, bool)
                or not isinstance(result.threshold_db, (int, float))
                or not math.isfinite(result.threshold_db) or not -60 <= result.threshold_db <= -30):
            raise ValueError('环境降噪门限应为 -60 至 -30 dB')
        if result.mode not in ('jing', 'soft_gate', 'gtcrn'):
            raise ValueError('环境降噪方案无效')
        if type(result.output_guard) is not bool:
            raise ValueError('模型静音保护设置无效')
        if (isinstance(result.strength, bool) or not isinstance(result.strength, (int, float))
                or not math.isfinite(result.strength) or not 0 <= result.strength <= 100):
            raise ValueError('频带抑制强度应为 0 至 100')
        if result.noise_profile is not None:
            values = result.noise_profile
            if (not isinstance(values, (list, tuple)) or len(values) != 16
                    or any(isinstance(x, bool) or not isinstance(x, (int, float))
                           or not math.isfinite(x) or not 1e-12 <= x <= 4 for x in values)):
                raise ValueError('底噪频带配置无效')
            result = replace(result, noise_profile=tuple(float(x) for x in values))
        # test.5 profiles contain SVF energies, not FFT powers. Never reuse them.
        if legacy_profile:
            result = replace(result, noise_profile=None, profile_version=2)
        return result


def load_config(root, input_key):
    """A noise measurement is specific to the selected physical microphone."""
    try:
        path = root / 'noise-rack.json'
        if path.stat().st_size > 8192:
            return NoiseRackConfig()
        raw = json.loads(path.read_text(encoding='utf-8'))
        if raw['input_key'] == input_key and input_key:
            return NoiseRackConfig.parse(raw['config'])
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return NoiseRackConfig()


def save_config(root, input_key, config):
    from .domain import atomic_json
    config = NoiseRackConfig.parse(asdict(config))
    if input_key:
        atomic_json(root / 'noise-rack.json', dict(input_key=input_key, config=asdict(config)))


class InputNoiseRack:
    """80 Hz low-cut before RNNoise; optional recovered JING or soft expansion.

    Only explicit calibration learns the microphone noise profile. Speech aborts
    learning; runtime speech never automatically becomes a new noise profile.
    """
    def __init__(self, config=None):
        import numpy as np
        from scipy.signal import butter
        from .gate import StreamingSoftGate
        from .jing_denoise import JingDenoiser
        self.config = NoiseRackConfig.parse(config)
        self.sos = butter(2, 80, btype='highpass', fs=48000, output='sos')
        self.filter_state = np.zeros((len(self.sos), 2), dtype=np.float64)
        # Neural cleanup already attenuates non-speech. Keep the following
        # pause expander gentle, with more hysteresis/hold for quiet endings.
        self.gate = StreamingSoftGate(hysteresis_db=10, hold_ms=300,
            release_ms=220, floor_db=-36, speech_threshold=.3, soft_vad=True)
        self.jing_gate = StreamingSoftGate()
        self.output_gate = StreamingSoftGate(hold_ms=500, release_ms=250,
            floor_db=-18, bypass_threshold_db=-100)
        self.jing = JingDenoiser(self.config.noise_profile)
        self.neural = None
        self.reset()

    def reset(self):
        self.filter_state.fill(0)
        self.gate.reset()
        self.jing_gate.reset()
        self.output_gate.reset()
        self.jing.set_profile(self.config.noise_profile)
        self.jing.reset()
        self._levels = None
        self._settle = 0
        self.calibration_result = None
        import numpy as np
        self._power_history = np.zeros((4, 16), dtype=np.float64)
        self._pending_powers = None
        self._last_probability = 0.
        self._tail_history = [False, False]
        self._neural_strength = .5
        if self.neural is not None:
            self.neural.reset()

    def configure(self, value):
        config = NoiseRackConfig.parse(value)
        if config != self.config:
            continuous = (config.enabled == self.config.enabled and config.mode == self.config.mode
                          and config.noise_profile == self.config.noise_profile)
            self.config = config
            # A live strength/threshold change must not erase the STFT overlap
            # or the speech tail. Gain stages already smooth these controls.
            if not continuous:
                self.reset()

    def begin_calibration(self):
        if not self.config.enabled:
            raise ValueError('请先开启环境降噪增强')
        if self.config.mode == 'gtcrn':
            raise ValueError('AI 环境降噪无需测量底噪；可直接讲话并调节强度')
        # Discard 500 ms of denoiser/VAD history; JING then observes 3 seconds.
        self._levels, self._settle = [], 50
        self.calibration_result = None

    def invalidate_profile(self):
        self.config = replace(self.config, noise_profile=None)
        self.reset()

    def warmup(self):
        import numpy as np
        if self.config.mode == 'gtcrn':
            if self.neural is None:
                from .neural_denoise import NeuralDenoiser
                self.neural = NeuralDenoiser()
            self.neural.process(np.zeros(4800, dtype=np.float32), self.config.strength)
            self.neural.reset()
            return
        self.jing.process(np.zeros(480, dtype=np.float32), 0)
        self.jing.reset()

    def guard_output(self, samples):
        import numpy as np
        if not self.config.enabled or not self.config.output_guard:
            return samples
        if not np.isfinite(samples).all():
            raise ValueError('音色输出包含无效数值')
        # This detector observes converted audio itself. Feeding it the current
        # microphone VAD would be wrong because RVC/SOLA have their own timing.
        return self.output_gate.process(samples, -60.)

    def filter_input(self, samples):
        import numpy as np
        from scipy.signal import sosfilt
        if not self.config.enabled:
            return samples
        samples = np.nan_to_num(np.asarray(samples, dtype=np.float32), nan=0., posinf=0., neginf=0.)
        filtered, self.filter_state = sosfilt(self.sos, samples, zi=self.filter_state)
        filtered = filtered.astype(np.float32)
        if self.config.mode == 'jing':
            # Measure before the neural filter, which can already erase most
            # steady noise. Temporarily relax frequency suppression while
            # measuring, so the downstream VAD can still hear quiet speech.
            filtered, powers = self.jing.process(filtered,
                0. if self._levels is not None else self.config.strength,
                speech_probability=self._last_probability)
            joined = np.concatenate((self._power_history, powers))
            self._pending_powers = joined[:len(powers)]
            self._power_history = joined[-4:].copy()
        return filtered

    def process_input(self, samples, denoiser, strength):
        """Run linked 10 ms stages so profile changes never depend on RVC blocks."""
        import numpy as np
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or samples.size % 480:
            raise ValueError('输入机架需要完整的 10 ms 单声道音频')
        if self.config.mode == 'gtcrn':
            if self.neural is None:
                self.warmup()
            # Replace the RNNoise pass instead of stacking two neural filters.
            # No VAD gate is applied to this branch; it would shave quiet tails.
            filtered = self.filter_input(samples)
            cleaned = self.neural.process(filtered, self.config.strength)
            denoiser.frame_speech_probabilities = np.empty(0, np.float32)
            denoiser.speech_probability = 0.
            return cleaned
        output, probabilities = np.empty_like(samples), []
        probability = 0.
        for index, frame in enumerate(samples.reshape(-1, 480)):
            # JING already attenuates noisy spectral gaps. A second broadband
            # RNNoise residual gate shaves quiet speech; use one neural pass.
            filtered = self.filter_input(frame)
            neural_strength = strength
            if self.config.mode == 'jing':
                tail, self._tail_history = self._tail_history[0], [self._tail_history[1],self.jing.fading_tail]
                target = .3 if tail else .5
                self._neural_strength += min(.05,max(-.05,target-self._neural_strength))
                # This is the delayed, already spectrally cleaned dry path in
                # RNNoise, never raw mic. Relax the neural mix only for an
                # observed fading continuation, aligned with its 20 ms output.
                neural_strength = min(strength,self._neural_strength)
            cleaned = denoiser.process(filtered, neural_strength)
            aligned = denoiser.frame_speech_probabilities.copy()
            self._last_probability = float(aligned[-1]) if len(aligned) else 0.
            probability = max(probability, denoiser.speech_probability)
            probabilities.append(aligned)
            output[index*480:(index+1)*480] = self.process_gate(cleaned, aligned)
        denoiser.frame_speech_probabilities = (np.concatenate(probabilities) if probabilities
                                             else np.empty(0, np.float32))
        denoiser.speech_probability = probability
        return output

    def process_gate(self, samples, probabilities):
        import numpy as np
        if not self.config.enabled:
            return samples
        samples = np.asarray(samples, dtype=np.float32)
        probabilities = np.asarray(probabilities, dtype=np.float32)
        if samples.ndim != 1 or samples.size % 480 or probabilities.shape != (samples.size // 480,):
            raise ValueError('环境降噪需要对齐的 10 ms 人声检测帧')
        pending = self._pending_powers
        self._pending_powers = None
        if self.config.mode == 'jing' and (pending is None or pending.shape != (samples.size // 240, 16)):
            raise ValueError('声核降噪需要先处理对应的麦克风输入帧')
        output = np.empty_like(samples)
        for index, (frame, probability) in enumerate(zip(samples.reshape(-1, 480), probabilities)):
            if self.config.mode == 'jing':
                powers = pending[index*2:(index+1)*2]
                processed = frame
            else:
                processed = self.gate.process(frame, self.config.threshold_db, [probability])
                powers = None
            output[index * 480:(index + 1) * 480] = processed
            if self._levels is None:
                continue
            if self._settle:
                self._settle -= 1
                continue
            if not math.isfinite(float(probability)) or probability >= .3:
                self.calibration_result = dict(ok=False, message='检测到人声，底噪测量已取消；请保持安静后重试。')
                self._levels = None
                continue
            if self.config.mode == 'jing':
                self._levels.extend(powers.copy())
                if len(self._levels) >= 600:
                    from .jing_denoise import trimmed_noise_profile
                    try:
                        profile = trimmed_noise_profile(self._levels[:600])
                        self.config = replace(self.config, noise_profile=tuple(float(x) for x in profile))
                        self.jing.set_profile(profile)
                        self.calibration_result = dict(ok=True, noise_profile=list(profile),
                            message='底噪已记录；轻声或尾音变短时调低频带抑制强度。')
                    except ValueError as error:
                        self.calibration_result = dict(ok=False, message=str(error))
                    self._levels = None
                continue
            level = 10 * math.log10(max(float(np.mean(frame.astype(np.float64) ** 2)), 1e-12))
            self._levels.append(10. ** (level / 10.))
            if len(self._levels) >= 300:
                # Never permit calibration to set an aggressive speech threshold.
                # Port JING's lower-80% power mean: transient clicks cannot
                # raise the learned floor by occupying the loudest tail.
                keep = max(1, len(self._levels) * 4 // 5)
                power = float(np.sort(self._levels)[:keep].mean())
                floor_db = 10. * math.log10(max(power, 1e-12))
                threshold = round(min(-36., max(-55., floor_db + 6)), 1)
                self.config = replace(self.config, threshold_db=threshold)
                self.calibration_result = dict(ok=True, threshold_db=threshold,
                    message='底噪测量完成；请用轻声试音，尾音变短时调低门限。')
                self._levels = None
        return output

    def snapshot(self):
        return dict(enabled=self.config.enabled, threshold_db=self.config.threshold_db,
                    mode=self.config.mode, strength=self.config.strength,
                    profile_ready=self.config.noise_profile is not None,
                    output_guard=self.config.output_guard,
                    profile_version=self.config.profile_version,
                    calibrating=self._levels is not None,
                    calibration_frames=len(self._levels) if self._levels is not None else 0,
                    added_buffer_ms=(14 if self.config.mode == 'gtcrn' else
                        10 if self.config.mode == 'jing' else 0) if self.config.enabled else 0,
                    active_processor=('GTCRN' if self.config.mode == 'gtcrn' else
                        'RNNoise + 16-band' if self.config.mode == 'jing' and self.config.noise_profile else
                        'RNNoise + pause gate' if self.config.mode == 'soft_gate' else 'RNNoise; profile missing'),
                    neural_ready=self.neural is not None,
                    attenuation_db=round(self.neural.reduction_db, 1) if self.neural is not None and self.config.mode == 'gtcrn' else None)
