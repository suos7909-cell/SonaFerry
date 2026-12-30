"""Two explicit, independently verified Feed transports; never automatic fallback."""
from .voxmod_audio_sink import (VoxModAudioSink as FeedAudioSink,
    WindowsIoctlTransport as Win32FeedTransport, verify_native_identity as verify_feed_identity)
from .compat_audio_sink import CompatAudioSink
from .compat_audio_descriptor import SINK_KIND as COMPAT_SINK_KIND


def create_audio_sink(spec, **kwargs):
    from .driver_feed_protocol import normalize_feed_sink
    normalized = normalize_feed_sink(spec)
    if normalized is None:
        raise ValueError('Feed 输出需要明确的声卡线路')
    kind = CompatAudioSink if normalized['kind'] == COMPAT_SINK_KIND else FeedAudioSink
    return kind(normalized, **kwargs)


def audio_sink_capabilities():
    from .voxmod_audio_descriptor import audio_sink_capabilities as native_capabilities
    return (*native_capabilities(), COMPAT_SINK_KIND)
