"""Pinned Windows source-build assets. Never fetch anything during voice use."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys

from .domain import app_root

_CROWD = ('https://huggingface.co/cci497/voxlock-multitalker-bilingual-onnx/resolve/'
          '7419f8123e4b0bff6e14765929bec27ddefea940/')
_SHERPA = 'https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/'
VERIFIER = '3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx'
FILES = {
    'enroll.onnx': (45522093, 'aed01c0c6979e021d22206e9cb1a4725a75d01e3e9495b71f7a6d08bc4583dc9', _CROWD),
    'chunk_int8.onnx': (56560721, '6bf4b07a78fc9c915cf175de6998c1db66af2d95447b4a81127ef3a9fd646dd2', _CROWD),
    VERIFIER: (28281165, '53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b', _SHERPA),
}
ORT_VERSION = '1.32.0'
SETUP_HINT = '请先双击“安装只听我说.bat”，准备好声纹模型后重启声渡。'


def directory():
    return app_root() / 'assets' / 'speaker-focus'


def runtime():
    return app_root() / '.experiments' / 'speaker-runtime'


def available():
    try:
        return ((runtime() / 'onnxruntime/__init__.py').is_file()
                and all((directory() / name).stat().st_size == row[0] for name, row in FILES.items()))
    except OSError:
        return False


def checked(name, root=None):
    size, digest, _ = FILES[name]
    path = (Path(root) if root is not None else directory()) / name
    try:
        with path.open('rb') as stream:
            raw = stream.read(size+1)
    except OSError:
        raise ValueError(SETUP_HINT) from None
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('声纹模型校验失败。' + SETUP_HINT)
    return raw


def ort_runtime():
    # Keep the main Torch environment intact. This private target is populated
    # by a hash-locked wheels-only setup step, outside model/user directories.
    if str(runtime()) not in sys.path:
        sys.path.append(str(runtime()))
    try:
        import onnxruntime as ort
    except (ImportError, OSError):
        raise ValueError(SETUP_HINT) from None
    if ort.__version__ != ORT_VERSION:
        raise ValueError('声纹运行库版本不匹配。' + SETUP_HINT)
    return ort
