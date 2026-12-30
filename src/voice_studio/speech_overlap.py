"""Short, bounded waveform alignment shared by the two local voice engines."""
import math
from functools import lru_cache
import numpy as np


def blend_speech_overlap(previous, current, fade, similarity):
    """Keep power across a weak SOLA match, preserving coherent vowels.

    A sum-to-one crossfade loses 3 dB at its midpoint for unrelated frames.
    Normalize the expected power using the measured correlation, reducing
    compensation when either side is quiet or one side dominates the other.
    """
    mixed = previous * (1 - fade) + current * fade
    if similarity is None or similarity >= .98:
        return mixed
    left = float(previous @ previous)
    right = float(current @ current)
    if min(left, right) < len(previous) * .0015**2:
        return mixed
    balance = 2. * math.sqrt(left*right) / (left+right)
    correction = (1. - max(0., float(similarity))) * balance
    return mixed / np.sqrt(1 - 2 * correction * fade * (1 - fade))


@lru_cache(maxsize=4)
def _alignment_weights(n):
    # Equal-power error is concentrated where both fades are audible.
    # Give the ends some weight as well to reject obviously unrelated hops.
    weights = .1 + .9*np.sin(np.linspace(0., np.pi, n))**4
    return weights/weights.sum()


def align_speech_hop(previous, available, radius):
    """Look +/- 4 ms around a fixed model crop, without changing the input clock.

    Skip silence, stationary offsets and strongly asymmetric transients. A
    confident nominal match wins. Otherwise require a material improvement
    and prefer the closest plausible alignment of the original waveform.
    """
    n = len(previous)
    middle = available[radius:radius+n]
    older = previous - np.mean(previous)
    energy = float(older @ older)
    newer = middle - np.mean(middle)
    current = float(newer @ newer)
    if (min(energy, current) < n*.0015**2 or max(energy, current) > 12 * min(energy, current)):
        return 0, None
    weights = _alignment_weights(n)
    older = previous.astype(np.float64) - weights @ previous
    energy = float((older*older) @ weights)
    centered = available.astype(np.float64)
    means = np.correlate(centered, weights, mode='valid')
    variances = np.correlate(centered*centered, weights, mode='valid') - means*means
    current = float(variances[radius])
    correlation = np.correlate(centered, older*weights, mode='valid')
    scores = correlation / np.sqrt(np.maximum(variances*energy, 1.e-16))
    nominal = float(np.clip(scores[radius], -1., 1.))
    if nominal > .76:
        return 0, nominal
    scores[(variances < .25*current) | (variances > 4.*current)] = -1.
    distance = np.abs(np.arange(-radius, radius+1))
    best = int(np.argmax(scores - .09*distance/radius))
    if scores[best] >= .45 and scores[best] - nominal >= .15:
        return best-radius, float(np.clip(scores[best], -1., 1.))
    return 0, nominal
