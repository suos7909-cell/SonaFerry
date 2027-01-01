"""Explicit workstation policy; original voice identities and routing are retained."""
from dataclasses import replace

from .domain import AudioSettings


# A requested floor, never a quoted physical round-trip latency.
LATENCY_PROFILES = (
    (80, '极速', .5, .03, '显卡余量充足'),
    (120, '轻量', .5, .03, '减少上下文计算，适合较慢的电脑'),
    (160, '均衡', 1., .04, '兼顾游戏和语音'),
    (200, '清晰', 1.5, .04, '保留更多咬字细节'),
    (240, '稳流', .5, .04, '游戏满载或偶尔断音'),
    (320, '兼容', .5, .04, 'CPU 或持续掉音'),
)


def cpu_threads(logical_cores: int | None, context: float) -> int:
    """Leave logical cores for audio callbacks and the foreground application."""
    cores = logical_cores or 2
    limit = 6 if context == .5 and cores >= 12 else 4
    return max(1, min(limit, cores // 2))


def with_latency(current: AudioSettings, milliseconds: int) -> AudioSettings:
    for ms, _, context, overlap, _ in LATENCY_PROFILES:
        if type(milliseconds) is int and ms == milliseconds:
            return replace(current, block_time=ms/1000, extra_time=context,
                           crossfade_time=overlap).validate()
    raise ValueError('请重新选择延迟档位')


def workstation_settings(current: AudioSettings) -> AudioSettings:
    """Use existing quality paths and CUDA FP32, with no voice/DSP substitution."""
    return replace(current, component='cuda13', inference_precision='float32',
                   device_index=-1,
                   extra_time=1.5, block_time=.2, crossfade_time=.04,
                   f0method='rmvpe').validate()
