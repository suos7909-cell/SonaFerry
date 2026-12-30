"""Optional monotonic pitch protection and unvoiced retrieval protection."""
import numpy as np


def soft_pitch_ceiling(f0, mode='off'):
    if mode not in ('off', 'natural', 'strong'):
        raise ValueError('不支持的音高保护方案')
    values = np.asarray(f0)
    if values.dtype.kind not in 'fiu' or not np.isfinite(values).all() or np.any(values < 0):
        raise ValueError('音高输出包含无效数值')
    if mode == 'off':
        return values
    knee, ceiling = (450., 700.) if mode == 'natural' else (350., 560.)
    result = values.astype(np.float32, copy=True)
    high = values > knee
    octaves = np.log2(values[high].astype(np.float64) / knee)
    span = np.log2(ceiling / knee)
    result[high] = knee * np.exp2(span * np.tanh(octaves / span))
    return result


def protect_unvoiced_features(retrieved, original, f0, strength=.5):
    """Retain pre-retrieval content on UV frames, never mix microphone PCM."""
    import torch
    if (not 0 <= strength <= 1 or retrieved.shape != original.shape
            or retrieved.ndim != 3 or f0.shape != retrieved.shape[:2]):
        raise ValueError('Invalid unvoiced feature protection input')
    weight = (f0 <= 0).to(retrieved.dtype).unsqueeze(-1) * strength
    return retrieved * (1 - weight) + original * weight
