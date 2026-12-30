"""Bounded, offline GTCRN streaming adapter; no audio devices or network.

Upstream: Xiaobin-Rong/gtcrn (MIT), pinned in tools/prepare_gtcrn.py.
48 kHz -> 16 kHz FIR -> causal 512/256 sqrt-Hann STFT -> ONNX -> FIR.
The fixed FIFO plus WOLA add 32 ms, FIR group delays add 2 ms. Wet/dry
mixing happens in the same spectral frame, never across unaligned signals.
"""
import hashlib
import math
from pathlib import Path

import numpy as np
from scipy.signal import firwin, lfilter


MODEL_SHA256 = 'b4718df6228e7bdf1a8a435cf98f838636eb2fd331acabf86ba87c5192ebcb87'


class NeuralDenoiser:
    algorithm_delay_samples = 1632  # 34 ms at 48 kHz, excluding device/RVC queues.

    def __init__(self, model=None):
        import onnxruntime as ort
        if model is None:
            from .domain import app_root
            model = app_root() / 'data/denoise/gtcrn.onnx'
        model = Path(model)
        if hashlib.sha256(model.read_bytes()).hexdigest() != MODEL_SHA256:
            raise ValueError('AI 降噪模型校验失败，请修复完整安装包')
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        self.session = ort.InferenceSession(str(model), options, providers=['CPUExecutionProvider'])
        self.window = np.sqrt(np.hanning(513)[:-1])
        self.fir = firwin(97, 7600, fs=48000)
        self.reset()

    def reset(self):
        self.down_state = np.zeros(96, np.float64)
        self.up_state = np.zeros(96, np.float64)
        self.pending = np.empty(0, np.float32)
        self.output = np.zeros(768, np.float32)
        self.previous = np.zeros(256, np.float32)
        self.overlap = np.zeros(256, np.float64)
        self.cache = dict(conv_cache=np.zeros((2, 1, 16, 16, 33), np.float32),
            tra_cache=np.zeros((2, 3, 1, 1, 16), np.float32),
            inter_cache=np.zeros((2, 1, 33, 16), np.float32))
        self.reduction_db = 0.

    def process(self, samples, strength=75.):
        samples = np.asarray(samples, dtype=np.float32)
        if (samples.ndim != 1 or samples.size % 480 or isinstance(strength, bool)
                or not math.isfinite(float(strength)) or not 0 <= float(strength) <= 100):
            raise ValueError('AI 降噪需要 48 kHz 完整 10 ms 单声道帧及 0–100 强度')
        samples = np.where(np.isfinite(samples) & (np.abs(samples) <= 4), samples, 0.).astype(np.float32)
        down, self.down_state = lfilter(self.fir, [1.], samples, zi=self.down_state)
        self.pending = np.concatenate((self.pending, down[::3].astype(np.float32)))
        generated = []
        wet = float(strength) / 100.
        while len(self.pending) >= 256:
            frame, self.pending = self.pending[:256], self.pending[256:]
            spectrum = np.fft.rfft(np.concatenate((self.previous, frame)) * self.window)
            self.previous[:] = frame
            features = np.stack((spectrum.real, spectrum.imag), axis=-1).astype(np.float32)[None, :, None, :]
            results = self.session.run(None, dict(mix=features, **self.cache))
            enhanced = results[0]
            if enhanced.shape != (1, 257, 1, 2) or any(not np.isfinite(x).all() for x in results):
                raise ValueError('AI 降噪返回无效数据，已停止处理；请切换原降噪方案')
            for key, state in zip(self.cache, results[1:]):
                if state.shape != self.cache[key].shape:
                    raise ValueError('AI 降噪状态维度不兼容')
                self.cache[key] = state
            estimated = enhanced[0, :, 0, 0] + 1j * enhanced[0, :, 0, 1]
            mixed = spectrum * (1. - wet) + estimated * wet
            synthesis = np.fft.irfft(mixed, n=512) * self.window
            generated.append(synthesis[:256] + self.overlap)
            self.overlap[:] = synthesis[256:]
            raw_power = float(np.vdot(spectrum, spectrum).real)
            clean_power = float(np.vdot(mixed, mixed).real)
            reduction = 10 * np.log10(max(raw_power, 1e-18) / max(clean_power, 1e-18))
            self.reduction_db = .9 * self.reduction_db + .1 * float(np.clip(reduction, -30, 80))
        if generated:
            low = np.concatenate(generated)
            up = np.zeros(len(low) * 3, np.float64)
            up[::3] = low
            restored, self.up_state = lfilter(self.fir * 3, [1.], up, zi=self.up_state)
            self.output = np.concatenate((self.output, restored.astype(np.float32)))
        if len(self.output) < len(samples):
            raise RuntimeError('AI 降噪输出缓冲不足')
        result, self.output = self.output[:len(samples)].copy(), self.output[len(samples):]
        return result
