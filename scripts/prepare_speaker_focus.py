"""Install the isolated local TSE runtime and pinned models for Windows x64."""
from pathlib import Path
import argparse
import hashlib
import os
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from voice_studio import speaker_assets as assets


def install_file(name, source=None):
    folder = assets.directory()
    try:
        assets.checked(name)
        return
    except ValueError:
        pass
    size, expected, base = assets.FILES[name]
    if source is None:
        from setup_windows import download
        return download(folder / name, base + name, size, expected, name)
    stream = (source / name).open('rb')
    with stream:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            path = Path(tmp.name)
            try:
                digest, count = hashlib.sha256(), 0
                while True:
                    block = stream.read(1 << 20)
                    if not block:
                        break
                    count += len(block)
                    if count > size:
                        raise ValueError('Unexpected length for ' + name)
                    digest.update(block)
                    tmp.write(block)
                if count != size or digest.hexdigest() != expected:
                    raise ValueError('File verification failed for ' + name)
            except BaseException:
                tmp.close()
                path.unlink(missing_ok=True)
                raise
    try:
        os.replace(path, folder / name)
    finally:
        path.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, help='Optional folder of the three original model files')
    opt = p.parse_args()
    if sys.platform != 'win32' or sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32:
        p.error('Use the Windows x64 Python 3.12 workstation environment')
    assets.directory().mkdir(parents=True, exist_ok=True)
    for filename in assets.FILES:
        install_file(filename, opt.source)
        print('Verified', filename, flush=True)
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', '--upgrade',
                    '--target', str(assets.runtime()), '--no-deps', '--require-hashes', '--only-binary=:all:',
                    '-r', str(ROOT / 'scripts/requirements-speaker-focus.txt')], check=True)
    print('ONNX Runtime', assets.ort_runtime().__version__, 'ready for local speaker enrollment.')


if __name__ == '__main__':
    main()
