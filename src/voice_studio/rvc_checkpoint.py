"""Inspect RVC exports in the import worker, away from the Qt process."""
from __future__ import annotations

import math
from pathlib import Path
import zipfile

MAX_WEIGHTS = 256 * 1024**2
_INVALID = '请选择 RVC 导出的 v1 / v2 推理模型（.pth）。不支持训练存档和脚本文件。'


def _numbers(seq, size, low, high):
    return (type(seq) in (list,tuple) and len(seq) == size
            and all(type(v) is int and low <= v <= high for v in seq))


def validate_layout(checkpoint):
    """Reject unsupported dimensions before constructing an inference network."""
    import torch

    if not isinstance(checkpoint, dict):
        raise ValueError(_INVALID)
    config = checkpoint.get('config')
    state = checkpoint.get('weight')
    version = checkpoint.get('version', 'v1')
    f0 = checkpoint.get('f0', 1)
    if (version not in ('v1','v2') or type(f0) is not int or f0 not in (0,1)
            or type(config) is not list or len(config) != 18
            or not isinstance(state, dict) or not 100 < len(state) <= 1400):
        raise ValueError(_INVALID)
    dim = 256 if version == 'v1' else 768
    sr, steps = config[-1], config[12]
    if (type(sr) is not int or sr not in (32000,40000,48000)
            or not _numbers(config[:8],8,1,2048) or config[2:8] != [192,192,768,2,6,3]
            or type(config[8]) not in (int,float) or not 0 <= config[8] <= 1
            or config[9] not in ('1','2')
            or not _numbers(config[10],3,1,17)
            or type(config[11]) not in (list,tuple) or len(config[11]) != 3
            or not all(_numbers(row,3,1,16) for row in config[11])
            or type(steps) not in (list,tuple) or len(steps) not in (4,5)
            or not _numbers(steps,len(steps),1,16) or math.prod(steps)*100 != sr
            or type(config[13]) is not int or config[13] != 512
            or not _numbers(config[14],len(steps),1,32)
            or not _numbers(config[15:17],2,1,8192) or config[16] != 256):
        raise ValueError('RVC 参数不受支持。请使用标准 32 / 40 / 48 kHz 导出模型。')
    total = 0
    for name, tensor in state.items():
        if (not isinstance(name,str) or not isinstance(tensor, torch.Tensor)
                or tensor.layout != torch.strided or tensor.device.type != 'cpu'
                or tensor.dtype not in (torch.float16, torch.float32, torch.bfloat16)
                or tensor.ndim > 5 or not tensor.numel()):
            raise ValueError(_INVALID)
        total += tensor.numel()*tensor.element_size()
        if total > MAX_WEIGHTS or not torch.isfinite(tensor).all():
            raise ValueError('RVC 权重过大或包含无效数值。')
    if ('enc_p.emb_phone.weight' not in state or 'emb_g.weight' not in state
            or tuple(state['enc_p.emb_phone.weight'].shape) != (192,dim)
            or state['emb_g.weight'].ndim != 2 or state['emb_g.weight'].shape[1] != 256
            or not 1 <= state['emb_g.weight'].shape[0] <= 8192):
        raise ValueError('音色权重维度与 RVC 版本不一致。')
    return dict(version=version, sample_rate=sr, dimension=dim, f0=bool(f0))


def inspect_checkpoint(path: Path):
    if not path.is_file() or not 0 < path.stat().st_size <= MAX_WEIGHTS or not zipfile.is_zipfile(path):
        raise ValueError(_INVALID)
    try:
        with zipfile.ZipFile(path) as archive:
            items = archive.infolist()
            if (not 100 < len(items) <= 2048 or sum(f.file_size for f in items) > MAX_WEIGHTS
                    or sum(f.filename.endswith('/data.pkl') for f in items) != 1
                    or any(f.filename.endswith('constants.pkl') or '/code/' in f.filename
                           or f.compress_type != zipfile.ZIP_STORED for f in items)):
                raise ValueError(_INVALID)
    except zipfile.BadZipFile as exc:
        raise ValueError(_INVALID) from exc
    import torch
    from infer.rtrvc import build_synthesizer

    if not hasattr(torch.serialization, 'get_unsafe_globals_in_checkpoint'):
        raise ValueError('请先更新主程序的 PyTorch 环境，再导入外部 RVC 权重。')
    try:
        if torch.serialization.get_unsafe_globals_in_checkpoint(path):
            raise ValueError(_INVALID)
        checkpoint = torch.load(path, map_location='cpu', weights_only=True)
    except Exception as exc:
        raise ValueError(_INVALID) from exc
    result = validate_layout(checkpoint)
    try:
        build_synthesizer(checkpoint, torch.device('cpu'), strict=True)
    except (TypeError, ValueError, RuntimeError, KeyError, IndexError) as exc:
        raise ValueError('RVC 模型结构与权重不匹配，请使用完整的标准导出文件。') from exc
    return result
