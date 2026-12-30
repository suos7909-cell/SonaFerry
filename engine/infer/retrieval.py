"""Finite inverse-square weights for nonnegative FAISS L2 distances."""
import numpy as np


def retrieval_weights(distances):
    values = np.asarray(distances)
    if values.ndim != 2 or not values.shape[1] or values.dtype.kind not in 'fiu':
        raise ValueError('FAISS distances must be a real matrix with neighbors')
    values = values.astype(np.float64)
    if not np.isfinite(values).all() or np.any(values < 0):
        raise ValueError('FAISS L2 distances must be finite and nonnegative')
    exact = values == 0
    has_exact = exact.any(axis=1)
    weights = np.zeros_like(values)
    weights[has_exact] = exact[has_exact] / exact[has_exact].sum(axis=1, keepdims=True)
    # Scaling by each row's nearest distance preserves inverse-square ratios.
    # Its largest weight is exactly one, including at floating-point extremes.
    with np.errstate(under='ignore'):
        positive = values[~has_exact]
        scaled = np.square(positive.min(axis=1, keepdims=True) / positive)
        weights[~has_exact] = scaled / scaled.sum(axis=1, keepdims=True)
        return weights.astype(np.float32)
