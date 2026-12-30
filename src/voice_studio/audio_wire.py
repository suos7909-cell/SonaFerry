"""Public framing of PCM inside verified WSS. This is not a crypto protocol."""
import array
import math
import struct
import sys

MAGIC = b'VXM2'
HEADER = struct.Struct('!4sQI')
MAX_SAMPLES = 24000
MAX_FRAME_BYTES = HEADER.size + MAX_SAMPLES * 4


def encode_frame(sequence: int, pcm: bytes) -> bytes:
    if type(sequence) is not int or not 0 <= sequence < 2**63:
        raise ValueError('Invalid audio sequence')
    validate_pcm(pcm)
    return HEADER.pack(MAGIC, sequence, len(pcm) // 4) + pcm


def validate_pcm(pcm: bytes):
    if not isinstance(pcm, bytes) or not pcm or len(pcm) % 4 or len(pcm) > MAX_SAMPLES * 4:
        raise ValueError('Invalid PCM size')
    values = array.array('f')
    values.frombytes(pcm)
    if sys.byteorder != 'little':
        values.byteswap()
    if any(not math.isfinite(value) or abs(value) > 1 for value in values):
        raise ValueError('Invalid PCM values')


def decode_frame(frame: bytes, *, expected_samples: int, expected_sequence: int):
    if not isinstance(frame, bytes) or not HEADER.size < len(frame) <= MAX_FRAME_BYTES:
        raise ValueError('Invalid audio frame length')
    magic, sequence, samples = HEADER.unpack_from(frame)
    if magic != MAGIC or sequence != expected_sequence or samples != expected_samples:
        raise ValueError('Invalid audio frame metadata')
    if samples * 4 != len(frame) - HEADER.size:
        raise ValueError('Invalid PCM length')
    pcm = frame[HEADER.size:]
    validate_pcm(pcm)
    return pcm
