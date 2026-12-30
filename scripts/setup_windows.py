"""Install SonaFerry's Windows runtime and verify the public RVC assets."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'data/windows-downloads.json'
REQUIREMENTS = ('requirements.txt', 'requirements-worker-cuda.txt')


def dependencies_ready():
    for filename in REQUIREMENTS:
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


def download(path, url, size, digest, label):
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
        end = min(start + 8 * 1024 * 1024, size) - 1
        headers = {'Accept-Encoding': 'identity'}
        if start or end < size - 1:
            headers['Range'] = f'bytes={start}-{end}'
        print(f'{label}  {start / 1e6:.1f} / {size / 1e6:.1f} MB', flush=True)
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=40) as response:
                if response.status == 200:
                    start = 0
                elif response.status != 206 or not response.headers.get('Content-Range', '').startswith(f'bytes {start}-'):
                    raise ValueError('Unexpected download range')
                with part.open('ab' if start else 'wb') as stream:
                    count = start
                    while buf := response.read(256 * 1024):
                        count += len(buf)
                        if count > size:
                            raise ValueError('Download exceeds expected size')
                        stream.write(buf)
                if count == start or (response.status == 200 and count < size):
                    raise ValueError('Incomplete server response')
            errors = 0
        except (OSError, ValueError, http.client.HTTPException) as exc:
            errors += 1
            if errors >= 5:
                raise
            print(f'Retrying {label}: {exc}', flush=True)
            time.sleep(errors)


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
    opt = args.parse_args()
    if sys.platform != 'win32' or sys.maxsize < 2**32 or sys.version_info[:2] != (3, 12):
        args.error('Windows x64 and Python 3.12 are required.')
    if Path(sys.prefix).resolve() != (ROOT / '.venv').resolve():
        args.error('Use .venv\\Scripts\\python.exe inside the extracted directory.')
    os.chdir(ROOT)
    if not dependencies_ready():
        if opt.check:
            raise RuntimeError('Install missing packages by running the launcher.')
        print('Installing the desktop and NVIDIA CUDA packages. This may take several minutes.', flush=True)
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                        '--prefer-binary', '--retries', '4', '--timeout', '90',
                        '-r', REQUIREMENTS[0], '-r', REQUIREMENTS[1]], check=True)
        if not dependencies_ready():
            raise RuntimeError('Incomplete Python installation. Please retry.')
    rows = json.loads(MANIFEST.read_text(encoding='utf8'))
    for relative, row in rows.items():
        path = (ROOT / relative).resolve()
        if not path.is_relative_to(ROOT):
            raise ValueError('Invalid asset path')
        fetch(path, row, opt.check)
    print('SonaFerry: core packages, Bunga, Ariff and inference assets verified.', flush=True)
    sys.path.insert(0, str(ROOT / 'src'))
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
