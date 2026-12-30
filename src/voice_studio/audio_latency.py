"""Bounded scheduling telemetry, separate from audio processing.

Device timestamps are mapped independently to the host monotonic clock.  The
result describes a processed input block reaching an output schedule, not the
semantic alignment of its speech or a verified microphone-to-listener delay.
"""
from collections import deque
from dataclasses import dataclass
import math
from numbers import Real


def _number(value):
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def map_callback_time(times, field, host_now):
    """Map one callback device timestamp to host time, or return unknown.

    A separate mapping is required for each stream: PortAudio timestamps are
    guaranteed to share the associated stream's clock, not perf_counter's epoch.
    This callback-local offset is an estimate and includes dispatch uncertainty.
    Missing/invalid timing never raises an exception into an audio callback.
    """
    if field not in ('inputBufferAdcTime', 'outputBufferDacTime'):
        return None
    try:
        read = times.get if isinstance(times, dict) else lambda key: getattr(times, key, None)
        current = _number(read('currentTime'))
        device = _number(read(field))
        host = _number(host_now)
        if current is None or device is None or host is None or (current == device == 0):
            return None
        delta = device - current
        # Normal audio buffers are well below ten seconds.  A small sign
        # tolerance admits timestamp precision around the callback boundary.
        if field == 'inputBufferAdcTime' and not -10 <= delta <= .005:
            return None
        if field == 'outputBufferDacTime' and not -.005 <= delta <= 10:
            return None
        mapped = host + delta
        return mapped if math.isfinite(mapped) and mapped >= 0 else None
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class InputStamp:
    sample_position: int | None = None
    captured_at: float | None = None
    ready_at: float | None = None
    adc_at: float | None = None


@dataclass(frozen=True, slots=True)
class BlockTiming:
    source: InputStamp
    processing_started_at: float | None = None
    processing_finished_at: float | None = None
    enqueued_at: float | None = None
    generation: int = 0


@dataclass(frozen=True, slots=True)
class PlaybackEvent:
    timing: BlockTiming
    rendered_at: float | None = None
    dac_at: float | None = None
    callback_offset_frames: int = 0


class _Window:
    def __init__(self, capacity):
        self.values = deque(maxlen=capacity)

    def duration(self, start, end):
        start, end = _number(start), _number(end)
        if start is None or end is None or end < start:
            return False
        self.values.append((end - start) * 1000)
        return True

    def snapshot(self):
        values = sorted(self.values)
        if not values:
            return dict(samples=0, p50_ms=None, p95_ms=None, p99_ms=None, max_ms=None)

        def percentile(fraction):
            position = (len(values) - 1) * fraction
            low = math.floor(position)
            high = math.ceil(position)
            return round(values[low] + (values[high] - values[low]) * (position - low), 3)

        return dict(samples=len(values), p50_ms=percentile(.5), p95_ms=percentile(.95),
                    p99_ms=percentile(.99), max_ms=round(values[-1], 3))


class PipelineLatency:
    """Worker-owned rolling statistics.  Do not call from audio callbacks."""
    STAGES = ('input_assembly', 'input_queue', 'processing', 'output_queue',
              'output_schedule_wait', 'callback_to_output_schedule')
    ALGORITHM_STAGES = {
        'dsp': ('input_denoise', 'gate', 'input_resample', 'model_and_transfer',
                'model_submit', 'readback_wait', 'output_dsp', 'output_denoise', 'silence_guard'),
        'rvc_host': ('hubert_host', 'retrieval_host', 'pitch_host', 'synthesis_host'),
    }

    def __init__(self, max_samples=256):
        if type(max_samples) is not int or not 1 <= max_samples <= 65536:
            raise ValueError('Invalid latency statistics capacity')
        self.capacity = max_samples
        self.reset()

    def reset(self, generation=None):
        self.generation = generation
        self.stages = {name: _Window(self.capacity) for name in self.STAGES}
        self.schedule_estimate = _Window(self.capacity)
        self.algorithm_stages = {group: {key: _Window(self.capacity) for key in keys}
                                 for group, keys in self.ALGORITHM_STAGES.items()}
        self.blocks_recorded = self.playback_blocks_observed = 0
        self.missing_device_timestamp_blocks = self.stale_generation_events = 0

    def _generation_matches(self, generation):
        if type(generation) is not int or generation < 0:
            return False
        if self.generation is None:
            self.generation = generation
        elif generation > self.generation:
            self.reset(generation)
        elif generation < self.generation:
            self.stale_generation_events += 1
            return False
        return True

    def record(self, timing):
        if (not isinstance(timing, BlockTiming) or not isinstance(timing.source, InputStamp)
                or not self._generation_matches(timing.generation)):
            return False
        source = timing.source
        self.blocks_recorded += 1
        self.stages['input_assembly'].duration(source.captured_at, source.ready_at)
        self.stages['input_queue'].duration(source.ready_at, timing.processing_started_at)
        self.stages['processing'].duration(timing.processing_started_at, timing.processing_finished_at)
        return True

    def observe_playback(self, event):
        if (not isinstance(event, PlaybackEvent) or not isinstance(event.timing, BlockTiming)
                or not isinstance(event.timing.source, InputStamp)
                or not self._generation_matches(event.timing.generation)):
            return False
        timing, source = event.timing, event.timing.source
        self.playback_blocks_observed += 1
        self.stages['output_queue'].duration(timing.enqueued_at, event.rendered_at)
        self.stages['output_schedule_wait'].duration(event.rendered_at, event.dac_at)
        self.stages['callback_to_output_schedule'].duration(source.captured_at, event.dac_at)
        if not self.schedule_estimate.duration(source.adc_at, event.dac_at):
            self.missing_device_timestamp_blocks += 1
        return True

    def observe_processing(self, dsp=None, rvc_host=None):
        """Completed kernel host intervals; parent/child stages can overlap."""
        for group, values in (('dsp', dsp), ('rvc_host', rvc_host)):
            if not isinstance(values, dict):
                continue
            for key, window in self.algorithm_stages[group].items():
                value = _number(values.get(key))
                if value is not None and value >= 0:
                    window.duration(0., value/1000.)

    def snapshot(self):
        return dict(schema='voxmod.pipeline-latency.v1',
                    scope='input_block_to_output_schedule_estimate',
                    clock_mapping='callback_local_host_offset_estimate',
                    semantic_alignment_verified=False, physical_latency_verified=False,
                    generation=self.generation, blocks_recorded=self.blocks_recorded,
                    playback_blocks_observed=self.playback_blocks_observed,
                    missing_device_timestamp_blocks=self.missing_device_timestamp_blocks,
                    stale_generation_events=self.stale_generation_events,
                    stages={key: value.snapshot() for key, value in self.stages.items()},
                    algorithm_stages={group: {key: value.snapshot() for key, value in windows.items()}
                                      for group, windows in self.algorithm_stages.items()},
                    algorithm_timing_scope='host_intervals_may_overlap_not_isolated_gpu_kernel_times',
                    schedule_estimate=self.schedule_estimate.snapshot())


def latency_diagnostic_text(snapshot):
    """UI text keeps unknown clocks and scheduling/content scopes distinct."""
    if not isinstance(snapshot, dict) or snapshot.get('schema') != 'voxmod.pipeline-latency.v1':
        return ''
    estimate = snapshot.get('schedule_estimate', {})
    p95 = _number(estimate.get('p95_ms')) if isinstance(estimate, dict) else None
    samples = estimate.get('samples', 0) if isinstance(estimate, dict) else 0
    headline = (f'输入块→输出调度估计 P95 {p95:.1f} ms（{samples} 块）'
        if type(samples) is int and samples > 0 and p95 is not None else
        '输入块→输出调度估计：暂无有效设备时间戳')
    stages = snapshot.get('stages', {})
    details = []
    for key, label in (('input_assembly', '采集拼块'), ('input_queue', '输入排队'),
                       ('processing', '完成处理'), ('output_queue', '输出排队／预留'),
                       ('output_schedule_wait', '设备调度等待')):
        entry = stages.get(key, {}) if isinstance(stages, dict) else {}
        value = _number(entry.get('p95_ms')) if isinstance(entry, dict) else None
        if value is not None:
            details.append(f'{label} P95 {value:.1f} ms')
    lines = [headline]
    if details:
        lines.append('；'.join(details))
    algorithms = snapshot.get('algorithm_stages', {})
    host = algorithms.get('rvc_host', {}) if isinstance(algorithms, dict) else {}
    neural = []
    for key, label in (('hubert_host', '内容编码'), ('pitch_host', 'F0'), ('synthesis_host', '合成')):
        entry = host.get(key, {}) if isinstance(host, dict) else {}
        value = _number(entry.get('p95_ms')) if isinstance(entry, dict) else None
        if value is not None:
            neural.append(f'{label} {value:.1f} ms')
    if neural:
        lines.append('算法主机阶段 P95：'+'；'.join(neural)+'（含调度／等待，非纯 GPU 算子耗时）。')
    lines.append('这是块调度估计，不是已验证的完整变声延迟；接缝、降噪内容位移及 OBS／游戏接收仍需回读。')
    if snapshot.get('endpoint') == 'feed_submission_only':
        lines.append('独立声卡仅记录提交，尚无输出端点播放或应用接收证明。')
    return '\n'.join(lines)
