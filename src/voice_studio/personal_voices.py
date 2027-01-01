"""User-owned voices. Only a checked, opaque ID crosses the UI/worker boundary."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unicodedata

from .domain import Model, atomic_json, user_root
from .model_store import digest

_ID = re.compile(r'local_[0-9a-f]{32}')
_HASH = re.compile(r'[0-9a-f]{64}')
_AUDIO_TYPES = ('.wav', '.mp3', '.flac', '.ogg')
MAX_AUDIO = 64 * 1024**2
MAX_WEIGHTS = 256 * 1024**2
MAX_INDEX = 512 * 1024**2
_GENDERS = {'male': '男声', 'female': '女声', 'neutral': '未分类'}
_MISSING = '此本机音色已被移除或文件不完整，请重新导入。'


def is_personal(identifier) -> bool:
    return isinstance(identifier, str) and _ID.fullmatch(identifier) is not None


def _library():
    base = user_root().resolve()
    target = base/'personal-voices'
    if target.resolve() != target:
        raise ValueError('本机音色目录异常，请检查应用数据目录。')
    return target


def _directory(identifier):
    if not is_personal(identifier):
        raise ValueError('请选择一个已导入的本机音色。')
    path = _library()/identifier
    if not path.is_dir() or path.resolve() != path:
        raise ValueError(_MISSING)
    return path


def _identity(kind, sha256, index_sha256):
    key = f'{kind}:{sha256}:{index_sha256 or ""}'
    return 'local_' + hashlib.sha256(key.encode('ascii')).hexdigest()[:32]


def check_label(name, gender):
    if not isinstance(name, str):
        raise ValueError('请填写音色名称。')
    name = name.strip()
    if not 1 <= len(name) <= 32 or any(unicodedata.category(c)[0] == 'C' or c in '<>\\/' for c in name):
        raise ValueError('名称需要 1 至 32 个字符，请去掉特殊符号。')
    if not isinstance(gender, str) or gender not in _GENDERS:
        raise ValueError('请选择音色分类。')
    return name


def _read(identifier):
    directory = _directory(identifier)
    manifest = directory/'voice.json'
    if manifest.resolve() != manifest or manifest.stat().st_size > 4096:
        raise ValueError(_MISSING)
    info = json.loads(manifest.read_text(encoding='utf-8'))
    if not isinstance(info,dict) or info.get('schema') != 1 or info.get('id') != identifier:
        raise ValueError(_MISSING)
    kind, sha, index_sha = (info.get(k) for k in ('kind','sha256','index_sha256'))
    version, rate = info.get('version'), info.get('sample_rate')
    size = info.get('size')
    reference = kind == 'reference'
    if (kind not in ('reference','rvc') or not isinstance(sha,str) or not _HASH.fullmatch(sha)
            or (index_sha is not None and (not isinstance(index_sha,str) or not _HASH.fullmatch(index_sha)))
            or identifier != _identity(kind,sha,index_sha)
            or type(size) is not int or not 0 < size <= (MAX_AUDIO if reference else MAX_WEIGHTS)
            or (reference and (version != 'xvc' or rate != 16000 or index_sha is not None))
            or (not reference and (version not in ('v1','v2') or rate not in (32000,40000,48000)))):
        raise ValueError(_MISSING)
    gender = info.get('gender')
    name = check_label(info.get('name'), gender)
    primary = directory/('reference.wav' if reference else 'model.pth')
    index = directory/'features.index' if index_sha else None
    if not primary.is_file() or primary.resolve() != primary:
        raise ValueError(_MISSING)
    if index and (not index.is_file() or index.resolve() != index):
        raise ValueError('音色索引已丢失，请重新导入。')
    type_label = '参考录音' if reference else f'RVC {version} · {rate // 1000} kHz'
    model = Model(id=identifier, name=name, gender=gender, category='我的音色',
                  subtitle=type_label, description=f'{_GENDERS[gender]} · {type_label} · 仅保存在本机',
                  weights=str(primary), sha256=sha, version=version, sample_rate=rate,
                  index=str(index) if index else None, size_bytes=size, rights='用户确认已获授权，仅本机使用',
                  color='#C07E53' if reference else '#60788B', symbol=name[0])
    return model, index_sha


def personal_models():
    rows = []
    try:
        root = _library()
        if root.is_dir():
            for path in root.iterdir():
                if not is_personal(path.name):
                    continue
                try:
                    rows.append(_read(path.name)[0])
                except (OSError, TypeError, ValueError, RecursionError, RuntimeError):
                    continue
    except (OSError, ValueError, RuntimeError):
        pass
    return sorted(rows,key=lambda row:(row.name.casefold(),row.id))


def verify_personal_model(model):
    current, index_hash = _read(model.id)
    if (current != model or Path(model.weights).stat().st_size != model.size_bytes
            or digest(Path(model.weights)) != model.sha256):
        raise ValueError('本机音色文件已发生变化，请重新导入。')
    if model.index and (Path(model.index).stat().st_size > MAX_INDEX or digest(Path(model.index)) != index_hash):
        raise ValueError('音色索引校验失败，请重新导入。')


def load_reference(identifier):
    try:
        model, _ = _read(identifier)
        if model.version != 'xvc':
            raise ValueError('请选择参考录音。')
        verify_personal_model(model)
    except OSError as exc:
        raise ValueError(_MISSING) from exc
    return Path(model.weights)


def remove_voice(identifier):
    """Remove only our managed copies. Do not follow links or remove extra files."""
    directory = _directory(identifier)
    files = list(directory.iterdir())
    for item in files:
        if item.name not in {'voice.json','reference.wav','model.pth','features.index'} or (
                not item.is_file() or item.resolve() != item):
            raise ValueError('音色目录包含其他文件，已取消移除。')
    for item in sorted(files,key=lambda p:p.name == 'voice.json'):
        item.unlink()
    directory.rmdir()


def _check_size(path, maximum):
    if not path.is_file() or not 0 < path.stat().st_size <= maximum:
        raise ValueError(f'文件不可读、为空或超过限制（{maximum//1024**2} MB）。')


def _copy(source, destination, maximum):
    _check_size(source,maximum)
    with source.open('rb') as reader, destination.open('xb') as writer:
        while data := reader.read(1024**2):
            if writer.tell() + len(data) > maximum:
                raise ValueError('文件已变化或超过大小限制。')
            writer.write(data)


def _reference(source, target):
    import numpy as np
    import soundfile as sf
    import soxr

    _check_size(source,MAX_AUDIO)
    if source.suffix.lower() not in _AUDIO_TYPES:
        raise ValueError('请选择 WAV、MP3、FLAC 或 OGG 录音。')
    try:
        with sf.SoundFile(str(source)) as audio:
            rate = audio.samplerate
            if not 8000 <= rate <= 192000 or audio.channels not in (1,2):
                raise ValueError('请使用 8 至 192 kHz 单声道或立体声录音。')
            if not 3*rate <= len(audio) <= 30*rate:
                raise ValueError('请截取 3 至 30 秒单人清晰说话的录音，建议 6 至 12 秒。')
            samples = audio.read(30*rate, dtype='float32', always_2d=True)
    except (OSError,RuntimeError) as exc:
        raise ValueError('无法解码这段录音，请转成 WAV 后重试。') from exc
    if not np.isfinite(samples).all() or np.mean(np.abs(samples) >= .999) > .02:
        raise ValueError('录音过载或包含无效采样，请降低音量后重录。')
    mono = samples.mean(axis=1)
    mono -= mono.mean()
    if rate != 16000:
        mono = soxr.resample(mono,rate,16000,quality='HQ')
    frames = mono[:len(mono)//320*320].reshape(-1,320)
    rms = np.sqrt(np.mean(frames**2,axis=1))
    active = np.flatnonzero(rms > max(.0015,float(np.percentile(rms,95))*.06)) if len(rms) else []
    if len(active) < 100:
        raise ValueError('录音太轻或有效声音不足两秒，请在安静处重新录制。')
    mono = mono[max(0,(active[0]-6)*320):min(len(mono),(active[-1]+7)*320)]
    mono *= min(8.,.9 / float(np.abs(mono).max()))
    sf.write(str(target),mono,16000,format='WAV',subtype='PCM_16')
    return dict(version='xvc',sample_rate=16000)


def import_voice(*, kind, source, name, gender, consent, index=None):
    """Run in a disposable process. Publish only after validating all copied files."""
    if consent is not True:
        raise ValueError('请先确认你有权使用此录音或模型。')
    name = check_label(name,gender)
    if kind not in ('reference','rvc') or (kind == 'reference' and index is not None):
        raise ValueError('请选择参考录音或 RVC 推理模型。')
    source = Path(source)
    root = _library()
    root.mkdir(parents=True,exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.import-',dir=root))
    try:
        index_hash = None
        if kind == 'reference':
            primary = staging/'reference.wav'
            details = _reference(source,primary)
        else:
            if source.suffix.lower() != '.pth':
                raise ValueError('请选择 .pth 推理模型。')
            from .rvc_checkpoint import inspect_checkpoint
            primary = staging/'model.pth'
            _copy(source,primary,MAX_WEIGHTS)
            details = inspect_checkpoint(primary)
            if index is not None:
                from infer.rvc_index import load_feature_index
                if Path(index).suffix.lower() != '.index':
                    raise ValueError('请选择匹配的 .index 特征文件。')
                copied = staging/'features.index'
                _copy(Path(index),copied,MAX_INDEX)
                load_feature_index(copied,details['dimension'])
                index_hash = digest(copied)
        sha = digest(primary)
        identifier = _identity(kind,sha,index_hash)
        destination = root/identifier
        if destination.exists():
            raise ValueError('这份音色已导入，可直接在“我的音色”中使用。')
        atomic_json(staging/'voice.json', dict(schema=1, id=identifier, name=name, gender=gender,
                    kind=kind, size=primary.stat().st_size, sha256=sha, index_sha256=index_hash, **details))
        staging.rename(destination)
        return _read(identifier)[0]
    finally:
        if staging.exists() and staging.resolve().parent == root:
            shutil.rmtree(staging)
