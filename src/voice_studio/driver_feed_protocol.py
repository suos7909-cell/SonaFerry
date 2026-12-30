"""Explicit sink dispatch; native control packets and raw PCM remain separate."""
from .voxmod_audio_descriptor import normalize_sink as normalize_native_sink, validate_capture as validate_native_capture
from .compat_audio_descriptor import (SINK_KIND as COMPAT_SINK_KIND, normalize_sink as normalize_compat_sink,
    validate_capture as validate_compat_capture)
from .voxmod_audio_protocol import (SAMPLE_RATE, CHANNELS, BLOCK_ALIGN, encode_pcm16le,
    WIRE_MAX_SUBMIT_FRAMES as CHUNK_FRAMES)

CHUNK_BYTES = CHUNK_FRAMES * BLOCK_ALIGN
PERIOD_SECONDS = CHUNK_FRAMES / SAMPLE_RATE


def normalize_feed_sink(spec):
    if isinstance(spec, dict) and spec.get('kind') == COMPAT_SINK_KIND:
        return normalize_compat_sink(spec)
    return normalize_native_sink(spec)


def validate_feed_capture(spec, rows, *args, **kwargs):
    if isinstance(spec, dict) and spec.get('kind') == COMPAT_SINK_KIND:
        if args or kwargs:
            raise ValueError('兼容声卡只接受固定原始驱动描述，不接受替代描述')
        return validate_compat_capture(spec, rows)
    return validate_native_capture(spec, rows, *args, **kwargs)
