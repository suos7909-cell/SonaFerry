"""Worker-side stream continuity and bounded recovery of invalid render blocks."""
import math

import numpy as np


class NonFiniteRender(RuntimeError):
    """A completed render contains NaN/Inf; device and format errors stay fatal."""


class StreamRecovery:
    def __init__(self, kernel, channels, sample_rate=48000):
        self.kernel = kernel
        self.frames = kernel.block_frame
        if any(type(v) is not int or v <= 0 for v in (self.frames, channels, sample_rate)):
            raise ValueError('Invalid stream recovery dimensions')
        self.channels = channels
        fade_frames = min(self.frames, max(1, round(sample_rate * .005)))
        self.fade = np.linspace(0., 1., fade_frames, dtype=np.float32)[:, None]
        self.last_sample = np.zeros(channels, dtype=np.float32)
        self.fade_pending = False
        self.next_sample_position = None
        self.invalid_limit = max(3, math.ceil(sample_rate / self.frames))
        self.gap_resets = self.invalid_blocks = self.consecutive_invalid = 0

    def process(self, samples, *, sample_position=None):
        samples = np.asarray(samples, dtype=np.float32)
        if (samples.ndim != 2 or samples.shape[0] != self.frames
                or not samples.shape[1] or not np.isfinite(samples).all()):
            raise ValueError('Invalid microphone audio block')
        if sample_position is not None:
            if type(sample_position) is not int or sample_position < 0:
                raise ValueError('Invalid input sample position')
            if self.next_sample_position is not None and sample_position != self.next_sample_position:
                self.kernel.reset_stream(preserve_output_guard=True)
                self.gap_resets += 1
                self.fade_pending = True
            self.next_sample_position = sample_position + self.frames
        else:
            self.next_sample_position = None
        try:
            output = np.asarray(self.kernel.process(samples), dtype=np.float32)
            if output.shape != (self.frames, self.channels):
                raise ValueError('Inference returned an invalid audio block shape')
            if not np.isfinite(output).all():
                raise NonFiniteRender('音色输出包含无效数值')
        except NonFiniteRender as error:
            self.invalid_blocks += 1
            self.consecutive_invalid += 1
            self.kernel.reset_stream(preserve_output_guard=True)
            if self.consecutive_invalid >= self.invalid_limit:
                raise RuntimeError('音色连续返回无效音频，已停止变声，请检查音色或推理后端') from error
            self.fade_pending = True
            output = self._transition(np.zeros((self.frames, self.channels), dtype=np.float32))
            self.fade_pending = True
            return output
        self.consecutive_invalid = 0
        return self._transition(output)

    def _transition(self, output):
        if self.fade_pending:
            output = output.copy()
            count = len(self.fade)
            output[:count] = self.last_sample * (1-self.fade) + output[:count] * self.fade
            self.fade_pending = False
        self.last_sample[:] = output[-1]
        return output

    def snapshot(self):
        return dict(input_gap_resets=self.gap_resets, invalid_render_blocks=self.invalid_blocks,
                    consecutive_invalid_blocks=self.consecutive_invalid,
                    invalid_block_limit=self.invalid_limit)
