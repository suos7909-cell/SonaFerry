"""Independent protocol codecs; portable draft objects are not Windows wire.

These pure functions do no device I/O. The initial portable C++ transport has
32-byte structures with reserved tail fields. A Windows session-generation
header is a separate ABI and must never be inferred from this draft layout.
"""
from __future__ import annotations
from dataclasses import dataclass
from enum import IntEnum
import struct

PORTABLE_DRAFT_SCHEMA = 'voxmod-audio-portable-draft-v1'
WINDOWS_WIRE_SCHEMA = 'voxmod-audio-windows-wire-v1'
MAGIC = 0x31414D56
VERSION = 1
SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_BITS = 16
BLOCK_ALIGN = 4
MAXIMUM_QUEUE_FRAMES = 48000
_CAPS = struct.Struct('<IIIIHHIII')
_DRAFT_SUBMIT = struct.Struct('<IIIIQII')
_DRAFT_RESULT = struct.Struct('<IIQQQ')
_SESSION_COMMAND = struct.Struct('<IIIIQQ')
_SESSION_REPLY = struct.Struct('<IIIIQQ')
_WIRE_SUBMIT = struct.Struct('<IIIIQQ')
_WIRE_REPLY = struct.Struct('<IIIIQQQQQQ')
_STATS = struct.Struct('<IIIIQQQQQQQQQQQQ')
assert _CAPS.size == _DRAFT_SUBMIT.size == _DRAFT_RESULT.size == 32
assert _SESSION_COMMAND.size == _SESSION_REPLY.size == _WIRE_SUBMIT.size == 32
assert _WIRE_REPLY.size == 64 and _STATS.size == 112
WIRE_MAX_SUBMIT_FRAMES = 480
WIRE_QUEUE_FRAMES = 4800
WIRE_PREBUFFER_FRAMES = 960
IOCTL_GET_CAPS = 0x226000
IOCTL_ACQUIRE = 0x22A004
IOCTL_START = 0x22A008
IOCTL_SUBMIT = 0x22A00C
IOCTL_GET_STATS = 0x226010
IOCTL_RESET = 0x22A014
IOCTL_STOP = 0x22A018
IOCTL_RELEASE = 0x22A01C
SESSION_IOCTLS = frozenset((IOCTL_ACQUIRE, IOCTL_START, IOCTL_RESET, IOCTL_STOP, IOCTL_RELEASE))


class ProtocolError(ValueError):
    pass


class Status(IntEnum):
    OK = 0
    INVALID_ARGUMENT = 1
    INVALID_ALIGNMENT = 2
    INVALID_STATE = 3
    OWNER_REQUIRED = 4
    PRODUCER_BUSY = 5
    NOT_RUNNING = 6
    QUEUE_FULL = 7
    INVALID_SEQUENCE = 8
    INVALID_TIME = 9
    UNSUPPORTED_PROTOCOL = 10


@dataclass(frozen=True)
class DraftCapabilities:
    capacity_frames: int
    prebuffer_frames: int
    schema: str = PORTABLE_DRAFT_SCHEMA


@dataclass(frozen=True)
class DraftSubmitResult:
    status: Status
    accepted_frames: int
    queued_frames: int
    next_sequence: int
    schema: str = PORTABLE_DRAFT_SCHEMA


@dataclass(frozen=True)
class WireCapabilities:
    capacity_frames: int
    prebuffer_frames: int
    schema: str = WINDOWS_WIRE_SCHEMA


@dataclass(frozen=True)
class WireSubmitResult:
    status: Status
    generation: int
    sequence: int
    accepted_frames: int
    queued_frames: int
    next_sequence: int
    schema: str = WINDOWS_WIRE_SCHEMA


@dataclass(frozen=True)
class WireStats:
    flags: int
    generation: int
    next_sequence: int
    accepted_frames: int
    consumed_frames: int
    silence_frames: int
    rejected_overflow_frames: int
    queued_frames: int
    capacity_frames: int
    qpc_frequency: int
    qpc_now: int
    dropped_stale_frames: int
    late_dpc_count: int
    schema: str = WINDOWS_WIRE_SCHEMA


def _exact(data, size):
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) != size:
        raise ProtocolError('Independent audio reply has an invalid byte length')
    return bytes(data)


def _u64(value, label):
    if type(value) is not int or not 0 <= value < (1 << 64):
        raise ProtocolError('Invalid independent audio ' + label)
    return value


def _status(value):
    try:
        return Status(value)
    except ValueError:
        raise ProtocolError('Unknown independent audio status') from None


def decode_draft_capabilities(data):
    size, magic, version, rate, channels, bits, alignment, capacity, prebuffer = _CAPS.unpack(_exact(data, 32))
    if ((size, magic, version, rate, channels, bits, alignment) !=
            (32, MAGIC, VERSION, SAMPLE_RATE, CHANNELS, SAMPLE_BITS, BLOCK_ALIGN)
            or not 1 <= capacity <= MAXIMUM_QUEUE_FRAMES or not 0 <= prebuffer < capacity):
        raise ProtocolError('Unsupported portable draft audio capabilities')
    return DraftCapabilities(capacity, prebuffer)


def encode_draft_submit(pcm, sequence):
    _u64(sequence, 'sequence')
    if (not isinstance(pcm, bytes) or not pcm or len(pcm) % BLOCK_ALIGN
            or len(pcm) > MAXIMUM_QUEUE_FRAMES * BLOCK_ALIGN or sequence == (1 << 64) - 1):
        raise ProtocolError('Invalid portable draft audio submission')
    return _DRAFT_SUBMIT.pack(32, MAGIC, VERSION, len(pcm), sequence, 0, 0) + pcm


def decode_draft_submit(data):
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 32:
        raise ProtocolError('Incomplete portable draft submission')
    size, magic, version, payload_bytes, sequence, reserved0, reserved1 = _DRAFT_SUBMIT.unpack(bytes(data[:32]))
    if (size != 32 or magic != MAGIC or version != VERSION or reserved0 or reserved1
            or payload_bytes != len(data)-32):
        raise ProtocolError('Invalid portable draft submission header')
    pcm = bytes(data[32:])
    # Reuse encoder validation without accepting a wire-generation tail here.
    encode_draft_submit(pcm, sequence)
    return sequence, pcm


def decode_draft_result(data, *, sent_frames, sequence, capacity_frames):
    _u64(sequence, 'sequence')
    if (type(sent_frames) is not int or not 1 <= sent_frames <= MAXIMUM_QUEUE_FRAMES
            or type(capacity_frames) is not int or not 1 <= capacity_frames <= MAXIMUM_QUEUE_FRAMES):
        raise ProtocolError('Invalid submission context')
    size, status, accepted, queued, next_sequence = _DRAFT_RESULT.unpack(_exact(data, 32))
    status = _status(status)
    if size != 32 or queued > capacity_frames:
        raise ProtocolError('Invalid portable draft acknowledgement')
    if status == Status.OK:
        if accepted != sent_frames or next_sequence != sequence + 1 or accepted > queued:
            raise ProtocolError('Portable draft acknowledgement does not match submission')
    elif accepted != 0:
        raise ProtocolError('Failed submission incorrectly claims accepted audio')
    # "Accepted" means driver queue admission. It is never an application-read
    # or audibility claim, including when all bytes were accepted.
    return DraftSubmitResult(status, accepted, queued, next_sequence)


def decode_wire_capabilities(data):
    # Shape is deliberately the same, but the returned type/schema is not a
    # portable draft object and the Windows-v1 queue contract is exact.
    draft = decode_draft_capabilities(data)
    if (draft.capacity_frames, draft.prebuffer_frames) != (WIRE_QUEUE_FRAMES, WIRE_PREBUFFER_FRAMES):
        raise ProtocolError('Unsupported Windows-v1 queue contract')
    return WireCapabilities(draft.capacity_frames, draft.prebuffer_frames)


def encode_session_command(generation):
    _u64(generation, 'generation')
    return _SESSION_COMMAND.pack(32, MAGIC, VERSION, 0, generation, 0)


def decode_session_reply(data, *, previous_generation):
    _u64(previous_generation, 'generation')
    size, magic, version, status, generation, sequence = _SESSION_REPLY.unpack(_exact(data, 32))
    status = _status(status)
    if (size, magic, version) != (32, MAGIC, VERSION):
        raise ProtocolError('Invalid Windows-v1 session reply')
    if status != Status.OK:
        raise ProtocolError('Independent audio session command failed: ' + status.name)
    if generation <= previous_generation or sequence != 0:
        raise ProtocolError('Independent audio session generation did not advance')
    return generation


def encode_wire_submit(pcm, *, sequence, generation):
    _u64(sequence, 'sequence');_u64(generation, 'generation')
    if (not generation or sequence == (1 << 64)-1 or not isinstance(pcm, bytes)
            or not 0 < len(pcm) <= WIRE_MAX_SUBMIT_FRAMES * BLOCK_ALIGN or len(pcm) % BLOCK_ALIGN):
        raise ProtocolError('Invalid Windows-v1 audio submission')
    return _WIRE_SUBMIT.pack(32, MAGIC, VERSION, len(pcm), sequence, generation) + pcm


def decode_wire_submit_reply(data, *, generation, sequence, sent_frames):
    values = _WIRE_REPLY.unpack(_exact(data, 64))
    size, magic, version, status, epoch, acknowledged, accepted, queued, next_sequence, reserved = values
    status = _status(status)
    _u64(generation, 'generation');_u64(sequence, 'sequence')
    if (not generation or type(sent_frames) is not int or not 1 <= sent_frames <= WIRE_MAX_SUBMIT_FRAMES
            or (size, magic, version) != (64, MAGIC, VERSION) or reserved
            or epoch != generation or acknowledged != sequence or queued > WIRE_QUEUE_FRAMES):
        raise ProtocolError('Invalid/stale Windows-v1 audio acknowledgement')
    if status == Status.OK:
        if accepted != sent_frames or next_sequence != sequence + 1 or accepted > queued:
            raise ProtocolError('Independent audio admission reply does not match request')
    elif accepted != 0 or next_sequence != sequence:
        raise ProtocolError('Rejected independent audio packet changed admission or sequence')
    return WireSubmitResult(status, epoch, acknowledged, accepted, queued, next_sequence)


def decode_wire_stats(data, *, generation, next_sequence):
    _u64(generation, 'generation'); _u64(next_sequence, 'sequence')
    size, magic, version, flags, *counters = _STATS.unpack(_exact(data, 112))
    stats = WireStats(flags, *counters)
    if ((size, magic, version) != (112, MAGIC, VERSION) or flags & ~15 or not generation
            or stats.generation != generation or stats.next_sequence != next_sequence
            or stats.capacity_frames != WIRE_QUEUE_FRAMES or stats.queued_frames > stats.capacity_frames
            or stats.consumed_frames > stats.accepted_frames or stats.qpc_frequency == 0):
        raise ProtocolError('Invalid/stale Windows-v1 audio statistics')
    return stats


def encode_pcm16le(audio, *, sample_rate=SAMPLE_RATE):
    import numpy as np
    if type(sample_rate) is not int or sample_rate != SAMPLE_RATE:
        raise ValueError('声域独立声卡仅接受48000Hz，不会隐式重采样')
    if not isinstance(audio, np.ndarray) or audio.dtype != np.dtype(np.float32):
        raise ValueError('声域独立声卡音频必须为float32')
    if audio.ndim == 1:
        channels = 1
    elif audio.ndim == 2 and audio.shape[1] in (1, 2):
        channels = audio.shape[1]
    else:
        raise ValueError('声域独立声卡仅接受单声道或双声道')
    if not np.isfinite(audio).all():
        raise ValueError('声域独立声卡不能提交非有限音频数值')
    data = audio.reshape(-1, channels)
    if channels == 1:
        data = np.repeat(data, 2, axis=1)
    return np.clip(np.rint(np.clip(data, -1, 1) * 32768), -32768, 32767).astype('<i2').tobytes(order='C')
