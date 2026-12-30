"""Explicit workstation policy; original voice identities and routing are retained."""
from dataclasses import replace

from .domain import AudioSettings


def workstation_settings(current: AudioSettings) -> AudioSettings:
    """Use existing quality paths and CUDA FP32, with no voice/DSP substitution."""
    return replace(current, component='cuda13', inference_precision='float32',
                   device_index=-1,
                   extra_time=1.5, block_time=.2, crossfade_time=.04,
                   f0method='rmvpe').validate()
