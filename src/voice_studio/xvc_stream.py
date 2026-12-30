"""Model-free X-VC live windows and output overlap, owned by one worker thread.

The upstream offline helper right-pads the end of a file. Live capture must
instead wait for real future PCM. A caller passes each returned window to its
real model and returns the completed, mono 16 kHz result to ``accept_output``.
This module neither invokes a model nor fabricates output on failure.
"""
from dataclasses import dataclass, field

import numpy as np
from .speech_overlap import align_speech_hop, blend_speech_overlap


@dataclass(frozen=True, eq=False)
class XvcWindow:
    """Owned input copy and identity token; samples are not telemetry."""
    samples: np.ndarray = field(repr=False)
    sample_position: int
    generation: int
    sequence: int


class XvcStream:
    """Fixed 120 ms hop with 120 ms real smooth/future context at 16 kHz.

    ``push`` accepts arbitrary-sized contiguous mono float32 capture chunks.
    ``next_window`` issues at most one model call at a time. ``accept_output``
    requires that exact token, so output completed after a reset cannot replay
    stale speech. The model worker performs tensor dimension/device conversion.

    Pending capacity includes the 1920 samples of smooth/future lookahead.
    Overflow clears past state and retains only the newest part of the incoming
    chunk, never combines old pending speech with a discontinuous fresh chunk.
    Counters are cumulative across reset/stop; generation invalidates tokens.
    No methods are audio-callback or cross-thread synchronization primitives.
    """
    sample_rate = 16000
    window_samples = 38400
    current_samples = 1920
    smooth_samples = 320
    alignment_radius = 64
    future_samples = 1600
    history_samples = 34560
    required_real_samples = current_samples + smooth_samples + future_samples

    def __init__(self, max_pending_hops=2):
        if type(max_pending_hops) is not int or not 2 <= max_pending_hops <= 16:
            raise ValueError('max_pending_hops must be an integer from 2 to 16')
        self.max_pending_samples = max_pending_hops * self.current_samples
        self._history = np.zeros(self.history_samples, dtype=np.float32)
        self._pending = np.zeros(self.max_pending_samples, dtype=np.float32)
        positions = np.linspace(0., 1., self.smooth_samples, dtype=np.float32)
        self._fade_in = .5 * (1. - np.cos(np.pi * positions))
        self._pending_count = self._history_real = 0
        self._pending_position = 0
        self._expected_input_position = None
        self._tail = self._inflight = None
        self._generation = self._sequence = 0
        self._stopped = False
        self._discontinuities = self._overflow_events = 0
        self._dropped_input_samples = self._invalidated_windows = 0
        self._emitted_samples = 0
        self._alignment_offset = self._aligned_hops = 0
        self._last_discontinuity = None

    @staticmethod
    def _validate_pcm(samples, *, length=None):
        if (not isinstance(samples, np.ndarray) or samples.dtype != np.dtype(np.float32)
                or samples.ndim != 1 or length is not None and len(samples) != length
                or not np.isfinite(samples).all()):
            raise ValueError('Expected finite mono float32 PCM' +
                             (f' with exactly {length} samples' if length is not None else ''))

    def _clear_data(self):
        self._history.fill(0)
        self._pending.fill(0)
        if self._tail is not None:
            self._tail.fill(0)
        if self._inflight is not None:
            self._invalidated_windows += 1
        self._tail = self._inflight = None
        self._pending_count = self._history_real = 0
        self._pending_position = 0
        self._expected_input_position = None
        self._generation += 1
        self._alignment_offset = 0

    def discontinuity(self, reason='input_gap'):
        """Discard all owned speech/history/tail and reject outstanding results."""
        if not isinstance(reason, str) or not 1 <= len(reason) <= 128:
            raise ValueError('A bounded discontinuity reason is required')
        self._dropped_input_samples += self._pending_count
        self._discontinuities += 1
        self._last_discontinuity = reason
        self._clear_data()

    def reset(self):
        """Begin a fresh active stream, without flushing incomplete future PCM."""
        self._clear_data()
        self._stopped = False

    def stop(self):
        """Erase owned PCM and stop; never right-pad or flush a partial window."""
        self._clear_data()
        self._stopped = True

    def push(self, samples, *, sample_position=None):
        """Copy real 16 kHz PCM; return True if a gap/overflow cleared state.

        Positions count source samples, including samples skipped upstream.
        Omitting a position asserts contiguous input; disconnection then needs
        an explicit ``discontinuity`` call from the capture owner.
        """
        if self._stopped:
            raise RuntimeError('Stream is stopped; reset before supplying PCM')
        self._validate_pcm(samples)
        if sample_position is not None and (type(sample_position) is not int or sample_position < 0):
            raise ValueError('sample_position must be a nonnegative integer')
        if not len(samples):
            return False
        start = (self._expected_input_position or 0) if sample_position is None else sample_position
        gap = self._expected_input_position is not None and start != self._expected_input_position
        overflow = (0 if gap else self._pending_count) + len(samples) > self.max_pending_samples
        if gap or overflow:
            self.discontinuity('input_gap' if gap else 'backlog_overflow')
        if overflow:
            self._overflow_events += 1
        trim = max(0, len(samples) - self.max_pending_samples)
        self._dropped_input_samples += trim
        retained = samples[trim:]
        if not self._pending_count:
            self._pending_position = start + trim
        end = self._pending_count + len(retained)
        self._pending[self._pending_count:end] = retained
        self._pending_count = end
        self._expected_input_position = start + len(samples)
        return gap or overflow

    def next_window(self):
        """Return a real-future-complete window, or None while collecting PCM."""
        if self._stopped:
            return None
        if self._inflight is not None:
            raise RuntimeError('Complete or invalidate the outstanding model window first')
        if self._pending_count < self.required_real_samples:
            return None
        data = np.empty(self.window_samples, dtype=np.float32)
        data[:self.history_samples] = self._history
        data[self.history_samples:] = self._pending[:self.required_real_samples]
        self._sequence += 1
        window = XvcWindow(data, self._pending_position, self._generation, self._sequence)
        hop = self.current_samples
        self._history[:-hop] = self._history[hop:]
        self._history[-hop:] = self._pending[:hop]
        self._history_real = min(self.history_samples, self._history_real + hop)
        remaining = self._pending_count - hop
        self._pending[:remaining] = self._pending[hop:self._pending_count]
        self._pending[remaining:] = 0
        self._pending_count = remaining
        self._pending_position += hop
        self._inflight = window
        return window

    def accept_output(self, window, samples):
        """Crop a completed real model window and align its first 20 ms.

        Nominal crop [34560:36480], next tail [36480:36800]. Both move
        together by at most 4 ms within this already-computed model window.
        Malformed/nonfinite results clear state and raise; no unconverted PCM
        or silence is returned as a substitute for a failed model result.
        """
        if (self._stopped or window is not self._inflight or window is None
                or window.generation != self._generation):
            raise ValueError('Model result is stale or does not own the outstanding window')
        try:
            self._validate_pcm(samples, length=self.window_samples)
            first = self.history_samples
            if self._tail is not None:
                r = self.alignment_radius
                search = samples[first-r:first+self.smooth_samples+r]
                self._alignment_offset, similarity = align_speech_hop(self._tail, search, r)
                first += self._alignment_offset
                self._aligned_hops += int(self._alignment_offset != 0)
            end = first + self.current_samples
            output = samples[first:end].copy()
            if self._tail is not None:
                output[:self.smooth_samples] = blend_speech_overlap(
                    self._tail, output[:self.smooth_samples], self._fade_in, similarity)
            if not np.isfinite(output).all():
                raise ValueError('Nonfinite blended model output')
            self._tail = samples[end:end + self.smooth_samples].copy()
        except ValueError:
            self.discontinuity('invalid_model_output')
            raise
        self._inflight = None
        self._emitted_samples += self.current_samples
        return output

    def snapshot(self):
        """Small JSON-safe lifetime counters; never includes captured audio."""
        return dict(sample_rate=self.sample_rate, window_samples=self.window_samples,
            current_samples=self.current_samples, smooth_samples=self.smooth_samples,
            future_samples=self.future_samples, history_samples=self.history_samples,
            required_real_samples=self.required_real_samples,
            max_pending_samples=self.max_pending_samples, pending_samples=self._pending_count,
            history_real_samples=self._history_real,
            tail_samples=len(self._tail) if self._tail is not None else 0,
            alignment_offset_samples=self._alignment_offset, aligned_hops=self._aligned_hops,
            inflight=self._inflight is not None, generation=self._generation,
            stopped=self._stopped, discontinuities=self._discontinuities,
            last_discontinuity=self._last_discontinuity, overflow_events=self._overflow_events,
            dropped_input_samples=self._dropped_input_samples,
            invalidated_windows=self._invalidated_windows, emitted_samples=self._emitted_samples)
