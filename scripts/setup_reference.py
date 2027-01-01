"""Opt-in installation of the fixed X-VC release and its inference environment."""
from __future__ import annotations

from io import BytesIO
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

if __package__:
    from .setup_windows import ROOT, download, verified
else:
    from setup_windows import ROOT, download, verified

sys.path.insert(0, str(ROOT / 'src'))
from voice_studio.xvc_engine import (
    XvcAssets, SOURCE_REVISION, PROVENANCE_SHA256, CHECKPOINT_BYTES,
    CHECKPOINT_SHA256, SPEAKER_SHA256, MODEL_REVISION,
)

PREFIX = f'X-VC-{SOURCE_REVISION}/'
ARCHIVE = f'https://codeload.github.com/Jerrister/X-VC/zip/{SOURCE_REVISION}'
LIMIT = 16 * 1024 * 1024


def pinned_files(assets):
    raw = assets._canonical_text(assets.manifest_path, limit=65536)
    if hashlib.sha256(raw).hexdigest() != PROVENANCE_SHA256:
        raise ValueError('X-VC 下载清单校验未通过，请重新解压发行包。')
    manifest = json.loads(raw)
    if manifest['source_revision'] != SOURCE_REVISION:
        raise ValueError('X-VC 项目版本不一致。')
    source = {'LICENSE': (1072, '75802be937ddc02983c87bdf64a9b6a38b383a68ee399ca3b34a0a60e5328c0e')}
    prefixes = {'speaker': 'eres2net/', 'tokenizer': 'glm-tokenizer/'}
    urls = {scope: manifest[scope+'_repository']+'/resolve/'+manifest[scope+'_revision']+'/'
            for scope in prefixes}
    files = {}
    for row in manifest['files']:
        name, scope = row['path'], row['scope']
        if scope == 'source':
            source[name] = (row['bytes'], row['sha256'])
        else:
            files[prefixes[scope]+name] = (urls[scope]+name, row['bytes'], row['sha256'])
    files['glm-tokenizer/LICENSE'] = (
        urls['tokenizer']+'LICENSE', 6490, '3b15c118c6ee08ae5e6e29e3ed5c9dc2ff20ac30ab0fc51e27c08e606c7e15fe')
    files['eres2net/pretrained_eres2net.ckpt'] = (
        urls['speaker']+'pretrained_eres2net.ckpt', 26725867, SPEAKER_SHA256)
    files['xvc/xvc.pt'] = (
        f'https://huggingface.co/chenxie95/X-VC/resolve/{MODEL_REVISION}/xvc.pt',
        CHECKPOINT_BYTES, CHECKPOINT_SHA256)
    return source, files


def matches(data, size, digest):
    return len(data) == size and hashlib.sha256(data).hexdigest() == digest


def install_source(dest, rows, raw):
    """Only materialize known files. No paths or permissions come from the archive."""
    if len(raw) > LIMIT:
        raise ValueError('X-VC 代码压缩包过大。')
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp, zipfile.ZipFile(BytesIO(raw)) as archive:
        stage = Path(tmp) / 'X-VC'
        for name, (size, digest) in rows.items():
            path = stage / name
            if not path.resolve().is_relative_to(stage.resolve()):
                raise ValueError('X-VC 文件名无效。')
            with archive.open(PREFIX + name) as stream:
                data = stream.read(2 * size + 1).replace(b'\r\n', b'\n')
            if not matches(data, size, digest):
                raise ValueError(f'X-VC 文件校验失败，文件为 {name}')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        stage.rename(dest)


def ensure_source(dest, rows, check):
    if dest.exists():
        for name, expected in rows.items():
            file = dest / name
            if not file.is_file() or not matches(XvcAssets._canonical_text(file), *expected):
                raise ValueError(f'本地 X-VC 有改动。请先备份并移走 .experiments/X-VC，再重试。异常文件为 {name}')
        return
    if check:
        raise FileNotFoundError('尚未安装 X-VC。')
    print('Downloading verified X-VC source ...', flush=True)
    with urllib.request.urlopen(ARCHIVE, timeout=60) as response:
        install_source(dest, rows, response.read(LIMIT+1))


def prepare_reference(check=False):
    print('X-VC | Built with glm-4 | 各组件许可见 THIRD_PARTY_NOTICES.md', flush=True)
    probe = 'import torch,sys;sys.exit(0 if torch.cuda.is_available() else 1)'
    if subprocess.run([sys.executable, '-I', '-B', '-c', probe]).returncode:
        raise RuntimeError('参考音色需要可用的 NVIDIA CUDA 设备。仍可用 RVC 音色。')
    assets = XvcAssets.default(ROOT)
    source, files = pinned_files(assets)
    ensure_source(assets.source_root, source, check)
    for name, (url, size, digest) in files.items():
        path = ROOT / '.experiments/assets' / name
        if verified(path, size, digest):
            continue
        if check:
            raise FileNotFoundError(f'参考音色组件缺失或损坏，请重新安装。异常文件为 {name}')
        download(path, url, size, digest, name)
    assets.require()
    script = ROOT / 'scripts/prepare_xvc_env.py'
    verify = [sys.executable, '-I', '-B', '-X', 'utf8', str(script), 'check']
    overlay = ROOT / '.experiments/xvc-env/Scripts/python.exe'
    completed = overlay.parents[1] / 'import-verification.json'
    if not (overlay.is_file() and completed.is_file()) or subprocess.run(
            verify, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        if check:
            raise RuntimeError('参考音色运行环境未就绪，请重新运行安装参考音色.bat。')
        for action in ('plan', 'install', 'verify'):
            subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(script), action], check=True)
    print('参考音色组件校验通过。回到添加音色窗口，点击重新检测。', flush=True)
