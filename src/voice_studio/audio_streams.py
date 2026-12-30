"""Open a complete audio route with a bounded latency fallback.

This module only controls the newly created streams. Device selection, fixed
callback block sizes and shared-mode WASAPI settings belong to the caller.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any


class AudioStreamOpenCancelled(RuntimeError):
    """Opening was cancelled after releasing every stream from that attempt."""


class AudioStreamCleanupError(RuntimeError):
    """An attempted route could not close fully; callers must not reopen it."""


def _cancelled(cancellation: Any) -> bool:
    if cancellation is None:
        return False
    if callable(cancellation):
        return bool(cancellation())
    return bool(cancellation.is_set())


def _check_cancelled(cancellation: Any) -> None:
    if _cancelled(cancellation):
        raise AudioStreamOpenCancelled("Audio stream opening was cancelled")


def _close_attempt(streams: Sequence[Any]) -> Exception | None:
    # Abort does not wait for queued output to drain when startup has failed.
    # Always close, including streams that were constructed but never started.
    close_error = None
    for stream in reversed(streams):
        try:
            stream.abort()
        except Exception:
            pass
        try:
            stream.close()
        except Exception as exc:
            if close_error is None:
                close_error = exc
    return close_error


def close_audio_streams(streams: Sequence[Any]) -> None:
    """Always try closing every owned stream, even when abort raises.

    Successful close releases the device even if abort failed. A close failure
    prevents callers from opening a replacement route over an owned device.
    """
    error = _close_attempt(streams)
    if error is not None:
        raise AudioStreamCleanupError("无法完全关闭音频设备，请重新检测设备或重启客户端") from error


def _latency_ms(stream: Any) -> float | None:
    # PortAudio reports the opened stream latency in seconds. It is a device
    # buffer estimate, not a measurement of end-to-end voice conversion delay.
    try:
        value = float(stream.latency)
    except Exception:
        return None
    return value * 1000 if math.isfinite(value) and value >= 0 else None


def open_audio_streams(
    sd: Any,
    stream_specs: Sequence[Mapping[str, Any]],
    cancellation: Any = None,
    *,
    preferred_latency: str = "low",
    before_attempt: Any = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Construct and start all streams, retrying low, high, then host default.

    Each spec contains a unique ``name`` (e.g. input/output/monitor), ``kind``
    (InputStream or OutputStream), and ``kwargs`` passed to sounddevice. Every
    option except latency is preserved, including callback, blocksize and
    extra_settings. The caller retains ownership of all returned streams.

    preferred_latency can select high or default after a runtime stability
    downgrade, so reopening does not repeat a known unsuitable low profile.
    before_attempt is an optional no-argument hook called before constructing
    each route, after the preceding failed attempt is closed. The caller may
    reset its preallocated callback pools here and must avoid I/O in the hook.
    Hook failures propagate directly without retrying a driver profile.

    A failed attempt is fully aborted and closed before another attempt starts.
    Cancellation accepts an Event or a callable and raises
    AudioStreamOpenCancelled after cleanup, without trying another profile.
    After all profiles fail, the final driver exception is re-raised.
    """
    profiles = ("low", "high", "default")
    if preferred_latency not in profiles:
        raise ValueError("Preferred latency must be low, high or default")
    specs = []
    names = set()
    for spec in stream_specs:
        name = spec["name"]
        kind = spec["kind"]
        if not isinstance(name, str) or not name or name in names:
            raise ValueError("Stream names must be nonempty and unique")
        if kind not in {"InputStream", "OutputStream"}:
            raise ValueError("Stream kind must be InputStream or OutputStream")
        specs.append((name, kind, dict(spec["kwargs"])))
        names.add(name)
    if not specs:
        raise ValueError("At least one audio stream is required")

    for attempt, profile in enumerate(profiles[profiles.index(preferred_latency):], start=1):
        streams = []
        _check_cancelled(cancellation)
        if before_attempt is not None:
            before_attempt()
        try:
            for _, kind, options in specs:
                _check_cancelled(cancellation)
                kwargs = dict(options)
                if profile == "default":
                    kwargs.pop("latency", None)
                else:
                    kwargs["latency"] = profile
                streams.append(getattr(sd, kind)(**kwargs))
            for stream in streams:
                _check_cancelled(cancellation)
                stream.start()
            _check_cancelled(cancellation)
        except BaseException as exc:
            close_error = _close_attempt(streams)
            if close_error is not None and isinstance(exc, Exception):
                # Do not open another route while an earlier stream may still
                # own the device. Other streams were still offered cleanup.
                raise AudioStreamCleanupError("Failed to close audio stream after opening failed") from close_error
            if isinstance(exc, AudioStreamOpenCancelled):
                raise
            if _cancelled(cancellation):
                raise AudioStreamOpenCancelled("Audio stream opening was cancelled") from exc
            if not isinstance(exc, Exception) or profile == "default":
                raise
            continue

        return streams, {
            "requested_latency": preferred_latency,
            "effective_latency": profile,
            "fallback_used": profile != preferred_latency,
            "stream_latencies_ms": {
                name: _latency_ms(stream) for (name, _, _), stream in zip(specs, streams)
            },
            "attempts": attempt,
        }

    raise AssertionError("Audio stream attempts were exhausted without a result")
