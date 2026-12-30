"""Preallocated bounded blocks; callbacks only copy samples and move indices.

CPython deque end operations are atomic. No GPU work, JSON, disk writes, or
waiting locks run in PortAudio callbacks. PortAudio/Python still aren't hard
real-time, so underruns remain visible and are measured.
"""
from collections import deque

import numpy as np

from .audio_latency import BlockTiming, InputStamp, PlaybackEvent, _number


def rvc_playback_reserve(frames):
    """40% of the 48 kHz model block, rounded to 20 ms callbacks, 40–80 ms."""
    if type(frames) is not int or frames <= 0:
        raise ValueError('Expected a positive RVC block size')
    return min(3840, max(1920, ((frames + 1200) // 2400) * 960))


class BlockPool:
    def __init__(self, frames: int, channels: int, count: int = 4, *, playback_reserve_frames: int = 0,
                 fade_frames: int = 0, sample_rate: int = 48000, playback_event_capacity: int = 128):
        if not isinstance(playback_reserve_frames, int) or playback_reserve_frames < 0:
            raise ValueError("Playback reserve must be a nonnegative integer frame count")
        if type(fade_frames) is not int or not 0 <= fade_frames <= 4800:
            raise ValueError('Stream edge fade must be a bounded integer frame count')
        if type(sample_rate) is not int or sample_rate <= 0:
            raise ValueError('Sample rate must be a positive integer')
        if type(playback_event_capacity) is not int or not 1 <= playback_event_capacity <= 4096:
            raise ValueError('Invalid playback event capacity')
        self.frames, self.channels = frames, channels
        self.sample_rate = sample_rate
        self.playback_reserve_frames = playback_reserve_frames
        self.blocks = [np.zeros((frames, channels), dtype=np.float32) for _ in range(count)]
        self.captured_at = [None] * count
        self.ready_at = [None] * count
        self.sample_positions = [None] * count
        self.adc_at = [None] * count
        self.timings = [None] * count
        # Single callback producer, single worker consumer.  Full telemetry
        # drops a new event, never PCM.  Slots are published only after writing;
        # the consumer releases a slot before advancing its read sequence.
        self._playback_events = [None] * playback_event_capacity
        self._event_write = self._event_read = 0
        self.playback_events_dropped = 0
        self._capture_position = 0
        self.free = deque(range(count))
        self.ready = deque()
        self.dropped = 0
        self.underruns = 0
        self.startup_underruns = 0
        self._played_chunk = False
        self._input_index = None
        self._input_offset = 0
        self._input_discard = 0
        self._output_index = None
        self._output_offset = 0
        self._playback_armed = True
        self._playback_reserve_remaining = 0
        self._starved_frames = 0
        self.fade_frames = fade_frames
        self._fade_in = (np.arange(1, fade_frames+1, dtype=np.float32) / max(1, fade_frames))
        self._fade_out = 1-self._fade_in
        self._edge_scratch = np.empty((fade_frames, channels), np.float32)
        self._last_output = np.zeros(channels, np.float32)
        self._gap_origin = np.zeros(channels, np.float32)
        self._resume_origin = np.zeros(channels, np.float32)
        self._gap_active = False
        self._gap_offset = 0
        self._resume_offset = fade_frames

    def produce(self, data, captured_at=None, *, timing=None):
        position = self._capture_position
        self._capture_position += self.frames
        try:
            index = self.free.popleft()
        except IndexError:
            self.dropped += 1
            return False
        if data.shape != self.blocks[index].shape:
            self.free.append(index)
            self.dropped += 1
            return False
        np.copyto(self.blocks[index], data)
        self.captured_at[index] = captured_at
        self.ready_at[index] = captured_at
        self.sample_positions[index] = position
        self.timings[index] = (timing if isinstance(timing, BlockTiming)
                              and isinstance(timing.source, InputStamp) else None)
        self.adc_at[index] = self.timings[index].source.adc_at if self.timings[index] else None
        self.ready.append(index)
        return True

    def _reject_input_chunk(self, frames):
        """Advance a rejected callback without stitching across its missing audio."""
        if self._input_index is not None:
            phase = self._input_offset
            self.release(self._input_index)
            self._input_index = None
            self._input_offset = 0
        else:
            phase = (self.frames - self._input_discard) % self.frames
        phase = (phase + frames) % self.frames
        self._input_discard = self.frames - phase if phase else 0

    def mark_input_gap(self):
        """Mark a driver-reported gap without joining a partial block across it."""
        # The driver does not report how many samples were lost. A synthetic
        # block-sized skip marks discontinuity, not a physical lost-sample count.
        self._capture_position += self.frames
        self._reject_input_chunk(0)

    def produce_chunk(self, data, captured_at=None, *, adc_at=None):
        """Assemble callback chunks into complete preallocated inference blocks.

        Chunks need not divide the inference block size. A bounded-pool overflow
        discards the remaining samples of that logical block before resuming at
        the next block boundary. Return False and count one drop per callback
        containing discarded samples. Only this producer may assemble chunks;
        do not interleave a second producer on the same pool.
        """
        count = data.shape[0] if data.ndim else 0
        position = self._capture_position
        self._capture_position += count
        if data.ndim != 2 or data.shape[1] != self.channels or count > self.frames:
            self._reject_input_chunk(count)
            self.dropped += 1
            return False
        offset = 0
        discarded = False
        while offset < count:
            if self._input_discard:
                skipped = min(self._input_discard, count - offset)
                offset += skipped
                self._input_discard -= skipped
                discarded = True
                continue
            if self._input_index is None:
                try:
                    self._input_index = self.free.popleft()
                except IndexError:
                    self._input_discard = self.frames
                    continue
                self._input_offset = 0
                self.captured_at[self._input_index] = captured_at
                self.ready_at[self._input_index] = None
                self.sample_positions[self._input_index] = position + offset
                adc = _number(adc_at)
                self.adc_at[self._input_index] = (adc + offset / self.sample_rate
                                                   if adc is not None else None)
                self.timings[self._input_index] = None
            copied = min(self.frames - self._input_offset, count - offset)
            np.copyto(
                self.blocks[self._input_index][self._input_offset:self._input_offset + copied],
                data[offset:offset + copied],
            )
            offset += copied
            self._input_offset += copied
            if self._input_offset == self.frames:
                self.ready_at[self._input_index] = captured_at
                self.ready.append(self._input_index)
                self._input_index = None
                self._input_offset = 0
        if discarded:
            self.dropped += 1
        return not discarded

    def take(self):
        try:
            index = self.ready.popleft()
            return index, self.blocks[index]
        except IndexError:
            return None

    def release(self, index):
        self.free.append(index)

    def take_latest(self):
        while len(self.ready) > 1:
            self.release(self.ready.popleft())
            self.dropped += 1
        return self.take()

    def render(self, output):
        item = self.take()
        if item is None:
            output.fill(0)
            self.underruns += 1
            return
        index, data = item
        if output.shape == data.shape:
            np.copyto(output, data)
        else:
            output.fill(0)
            self.underruns += 1
        self.release(index)

    def _silence(self, output):
        """Bounded, preallocated fade to silence on a real playback gap."""
        output.fill(0)
        if not self.fade_frames or not len(output):
            return
        if not self._gap_active:
            self._gap_active = True
            self._gap_offset = 0
            np.copyto(self._gap_origin, self._last_output)
        count = min(len(output), max(0, self.fade_frames-self._gap_offset))
        if count:
            np.multiply(self._gap_origin[None, :],
                self._fade_out[self._gap_offset:self._gap_offset+count, None], out=output[:count])
        self._gap_offset += len(output)
        np.copyto(self._last_output, output[-1])

    def _resume(self, output):
        if not self.fade_frames or not len(output):
            return
        if self._gap_active:
            self._gap_active = False
            self._resume_offset = 0
            np.copyto(self._resume_origin, self._last_output)
        count = min(len(output), self.fade_frames-self._resume_offset)
        if count:
            start = self._resume_offset
            # A short gap may end before the fade reaches zero. Crossfade from
            # its actual last sample rather than making a second hard edge.
            np.multiply(self._resume_origin[None, :], self._fade_out[start:start+count, None],
                        out=self._edge_scratch[:count])
            np.multiply(output[:count], self._fade_in[start:start+count, None], out=output[:count])
            np.add(output[:count], self._edge_scratch[:count], out=output[:count])
            self._resume_offset += count
        np.copyto(self._last_output, output[-1])

    def _record_playback(self, index, offset, rendered_at, dac_at):
        timing = self.timings[index]
        if not isinstance(timing, BlockTiming):
            return
        capacity = len(self._playback_events)
        if self._event_write - self._event_read >= capacity:
            self.playback_events_dropped += 1
            return
        dac = _number(dac_at)
        event = PlaybackEvent(timing, _number(rendered_at),
                              dac + offset / self.sample_rate if dac is not None else None,
                              offset)
        self._playback_events[self._event_write % capacity] = event
        self._event_write += 1

    def drain_playback_events(self):
        """Worker-side drain of completed first-sample render events."""
        events = []
        limit = self._event_write
        capacity = len(self._playback_events)
        while self._event_read < limit:
            index = self._event_read % capacity
            event = self._playback_events[index]
            self._playback_events[index] = None
            self._event_read += 1
            if event is not None:
                events.append(event)
        return events

    def render_chunk(self, output, *, rendered_at=None, dac_at=None):
        """Render FIFO slices with an optional startup/rebuffer jitter reserve.

        The reserve is silence inserted once a complete block becomes ready,
        before playing its first sample. It is consumed by sample count rather
        than callback count, and is not an underrun. Continuous FIFO playback
        retains this headroom without pausing between blocks. Don't extend
        a short missed callback with a second full startup delay.
        """
        if output.ndim != 2 or output.shape[1] != self.channels:
            output.fill(0)
            self.underruns += 1
            return
        offset = 0
        count = output.shape[0]
        while offset < count:
            if self._output_index is None:
                item = self.take()
                if item is None:
                    self._silence(output[offset:])
                    self.underruns += 1
                    if not self._played_chunk:
                        self.startup_underruns += 1
                    self._starved_frames += count - offset
                    if self._starved_frames >= self.playback_reserve_frames:
                        self._playback_armed = True
                    self._playback_reserve_remaining = 0
                    return
                self._output_index = item[0]
                self._output_offset = 0
                if self._playback_armed:
                    self._playback_reserve_remaining = self.playback_reserve_frames
                    self._playback_armed = False
            if self._playback_reserve_remaining:
                reserved = min(self._playback_reserve_remaining, count - offset)
                self._silence(output[offset:offset + reserved])
                offset += reserved
                self._playback_reserve_remaining -= reserved
                continue
            copied = min(self.frames - self._output_offset, count - offset)
            np.copyto(
                output[offset:offset + copied],
                self.blocks[self._output_index][self._output_offset:self._output_offset + copied],
            )
            self._resume(output[offset:offset+copied])
            self._played_chunk = True
            self._starved_frames = 0
            if self._output_offset == 0 and copied:
                self._record_playback(self._output_index, offset, rendered_at, dac_at)
            offset += copied
            self._output_offset += copied
            if self._output_offset == self.frames:
                self.release(self._output_index)
                self._output_index = None
                self._output_offset = 0

    def clear(self):
        """Clear queued and internal partial blocks while callbacks are stopped.

        Externally leased blocks from take()/take_latest() remain caller-owned.
        """
        while self.ready:
            self.release(self.ready.popleft())
        if self._input_index is not None:
            self.release(self._input_index)
            self._input_index = None
        if self._output_index is not None:
            self.release(self._output_index)
            self._output_index = None
        self._input_offset = self._output_offset = self._input_discard = 0
        self._capture_position = 0
        for index in range(len(self.blocks)):
            self.captured_at[index] = self.ready_at[index] = self.sample_positions[index] = None
            self.adc_at[index] = self.timings[index] = None
        for index in range(len(self._playback_events)):
            self._playback_events[index] = None
        self._event_write = self._event_read = self.playback_events_dropped = 0
        self._played_chunk = False
        self._starved_frames = 0
        self._playback_armed = True
        self._playback_reserve_remaining = 0
        self._last_output.fill(0)
        self._gap_active = False
        self._gap_offset = 0
        self._resume_offset = self.fade_frames
