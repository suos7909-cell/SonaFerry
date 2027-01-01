"""Install SonaFerry's Windows runtime and verify the public RVC assets."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.metadata
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'data/windows-downloads.json'
GPU_REQUIREMENTS = ('requirements.txt', 'requirements-worker-cuda.txt')
CPU_REQUIREMENTS = ('requirements.txt', 'requirements-windows-cpu.txt')


def cuda_supported():
    """Query the Windows system driver before downloading a CUDA wheel."""
    import ctypes
    try:
        driver = ctypes.WinDLL('nvcuda.dll', winmode=0x800)  # System32
        version, count = ctypes.c_int(), ctypes.c_int()
        if (driver.cuInit(0) or driver.cuDriverGetVersion(ctypes.byref(version))
                or version.value < 13000 or driver.cuDeviceGetCount(ctypes.byref(count))):
            return False
        for ordinal in range(count.value):
            major, minor = ctypes.c_int(), ctypes.c_int()
            if not driver.cuDeviceComputeCapability(ctypes.byref(major), ctypes.byref(minor), ordinal):
                if (major.value, minor.value) >= (7, 5):
                    return True
    except (OSError, AttributeError):
        pass
    return False


def select_requirements(*, cpu=False, cuda=False):
    if cpu:
        return CPU_REQUIREMENTS
    if cuda:
        return GPU_REQUIREMENTS
    try:
        torch = importlib.metadata.version('torch')
        if '+cpu' in torch:
            return CPU_REQUIREMENTS
        if '+cu' in torch:
            return GPU_REQUIREMENTS
    except importlib.metadata.PackageNotFoundError:
        pass
    return GPU_REQUIREMENTS if cuda_supported() else CPU_REQUIREMENTS


def dependencies_ready(requirements=None):
    for filename in requirements or select_requirements():
        for line in (ROOT / filename).read_text(encoding='utf8').splitlines():
            row = line.strip()
            if not row or row.startswith(('#', '--')):
                continue
            op = '==' if '==' in row else '>='
            name, version = row.split(op)
            try:
                current = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                return False
            if op == '==' and current != version:
                return False
            if op == '>=' and tuple(map(int, current.split('.')[:2])) < tuple(map(int, version.split('.'))):
                return False
    return True


def verified(path, size, digest):
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest() == digest


def download(path, url, size, digest, label, *, chunk_size=8*1024**2):
    # Use bounded ranges. A disconnect never invalidates previously completed chunks.
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(path.suffix + '.part')
    errors = 0
    restarts = 0
    while True:
        start = part.stat().st_size if part.exists() else 0
        if start >= size:
            if verified(part, size, digest):
                os.replace(part, path)
                return
            part.unlink()
            restarts += 1
            if restarts > 1:
                raise ValueError(f'SHA-256 mismatch: {label}')
            continue
        end = min(start + chunk_size, size) - 1
        headers = {'Accept-Encoding': 'identity'}
        if start or end < size - 1:
            headers['Range'] = f'bytes={start}-{end}'
        print(f'{label}  {start / 1e6:.1f} / {size / 1e6:.1f} MB', flush=True)
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=40) as response:
                # Some upstream CDNs send 200 with a valid Content-Range.
                # A full response to a resumed request must start from zero.
                header = response.headers.get('Content-Range', '')
                if response.status == 200 and not header:
                    start, last = 0, size - 1
                else:
                    span = re.fullmatch(r'bytes ([0-9]+)-([0-9]+)/([0-9]+)', header)
                    if response.status not in (200, 206) or not span:
                        raise ValueError('Unexpected download range')
                    first, last, total = map(int, span.groups())
                    if first != start or not first <= last < total or total != size:
                        raise ValueError('Wrong download range')
                with part.open('ab' if start else 'wb') as stream:
                    count = start
                    while buf := response.read(256 * 1024):
                        count += len(buf)
                        if count > last + 1:
                            raise ValueError('Download exceeds expected size')
                        stream.write(buf)
                if count != last + 1:
                    raise ValueError('Incomplete server response')
            errors = 0
        except (OSError, ValueError, http.client.HTTPException) as exc:
            errors += 1
            if errors >= 5:
                raise
            print(f'Retrying {label}: {exc}', flush=True)
            time.sleep(errors)


# Windows x64 CPython 3.12 artifacts from the official PyTorch indexes.
WHEELS = {
    'cu130': (
        ('torch-2.13.0', 1915519202, '2efab1e83604ca628c6d85b9e188c153690980498d1297081a9dad704919303c'),
        ('torchaudio-2.11.0', 1722734, 'f74949f9ace1e4a6cf9468bdb3211b9cfa0af6ea348125471ac71c8621d6c77d')),
    'cpu': (
        ('torch-2.13.0', 121933498, 'a8b450c1e58e5800e5b4691dac412f8d2d65a1dc3298166f91596603a3531e6f'),
        ('torchaudio-2.11.0', 326400, '95d517bd1a0a28dacd1c37550ced95cab64f3a7a4ef9b8219b41049388a71163')),
}


def torch_wheels(requirements):
    flavor = 'cpu' if requirements == CPU_REQUIREMENTS else 'cu130'
    wheels = []
    for package, size, digest in WHEELS[flavor]:
        filename = f'{package}+{flavor}-cp312-cp312-win_amd64.whl'
        path = ROOT / '.bootstrap' / filename
        if not verified(path, size, digest):
            url = f'https://download.pytorch.org/whl/{flavor}/' + filename.replace('+', '%2B')
            download(path, url, size, digest, package, chunk_size=32*1024**2)
        wheels.append(path)
    return wheels


def install_dependencies(requirements):
    cmd = [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
           '--prefer-binary', '--retries', '4', '--timeout', '90']
    if tuple(map(int, importlib.metadata.version('pip').split('.')[:2])) < (25, 2):
        subprocess.run([*cmd, 'pip>=25.2'], check=True)
    extra = [row.strip() for row in (ROOT / requirements[1]).read_text(encoding='utf-8').splitlines()
             if row.strip() and not row.strip().startswith(('#', '--'))]
    pinned = [row for row in extra if row.startswith(('torch==', 'torchaudio=='))]
    try:
        installed = all(importlib.metadata.version(name) == version
                        for name, version in (row.split('==') for row in pinned))
    except importlib.metadata.PackageNotFoundError:
        installed = False
    if not installed:
        wheels = torch_wheels(requirements)
        extra = [row for row in extra if row not in pinned] + [str(path) for path in wheels]
    subprocess.run([*cmd, '--resume-retries', '10', '-r', requirements[0], *extra], check=True)


def fetch(path, row, check=False):
    repo, revision, filename, size, digest = row
    if verified(path, size, digest):
        return
    if check:
        raise ValueError(f'Missing or invalid file: {path.name}')
    url = f'https://huggingface.co/{repo}/resolve/{revision}/{filename}'
    download(path, url, size, digest, filename)


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--check', action='store_true', help='Offline check of installed packages and RVC assets')
    args.add_argument('--setup-only', action='store_true', help='Install without opening the application')
    args.add_argument('--speaker', action='store_true', help='Retry optional speaker enrollment setup')
    backend = args.add_mutually_exclusive_group()
    backend.add_argument('--cpu', action='store_true', help='Use Windows CPU wheels for RVC')
    backend.add_argument('--cuda', action='store_true', help='Use NVIDIA CUDA 13 wheels')
    args.add_argument('--reference', action='store_true', help='Install or check the optional X-VC module')
    opt = args.parse_args()
    if sys.platform != 'win32' or sys.maxsize < 2**32 or sys.version_info[:2] != (3, 12):
        args.error('Windows x64 and Python 3.12 are required.')
    if Path(sys.prefix).resolve() != (ROOT / '.venv').resolve():
        args.error('Use .venv\\Scripts\\python.exe inside the extracted directory.')
    os.chdir(ROOT)
    requirements = select_requirements(cpu=opt.cpu, cuda=opt.cuda)
    if opt.reference and requirements == CPU_REQUIREMENTS:
        raise RuntimeError('参考音色需要 NVIDIA 显卡版。请关闭程序，安装显卡版后再重试。')
    if opt.cuda and not opt.check and not cuda_supported():
        raise RuntimeError('未检测到兼容 CUDA 13 的 NVIDIA 显卡和驱动，请先更新驱动或使用轻量版。')
    label = 'CPU' if requirements == CPU_REQUIREMENTS else 'NVIDIA CUDA'
    print(f'SonaFerry Windows / {label}', flush=True)
    if not dependencies_ready(requirements):
        if opt.check:
            raise RuntimeError('Install missing packages by running the launcher.')
        print(f'Installing the desktop and {label} packages. This may take several minutes.', flush=True)
        install_dependencies(requirements)
        if not dependencies_ready(requirements):
            raise RuntimeError('Incomplete Python installation. Please retry.')
    rows = json.loads(MANIFEST.read_text(encoding='utf8'))
    for relative, row in rows.items():
        path = (ROOT / relative).resolve()
        if not path.is_relative_to(ROOT):
            raise ValueError('Invalid asset path')
        fetch(path, row, opt.check)
    print('SonaFerry: core packages, Bunga, Ariff and inference assets verified.', flush=True)
    sys.path.insert(0, str(ROOT / 'src'))
    if opt.reference:
        from setup_reference import prepare_reference
        prepare_reference(check=opt.check)
    from voice_studio import speaker_assets
    if speaker_assets.available():
        print('Speaker enrollment is installed.')
        return
    if opt.check:
        print('Optional speaker enrollment missing. Run the speaker installer if needed.')
        return
    if opt.speaker:
        subprocess.run([sys.executable, '-X', 'utf8', 'scripts/prepare_speaker_focus.py'], check=True)
    else:
        print('Optional speaker enrollment is available via the separate speaker installer.')


if __name__ == '__main__':
    main()
