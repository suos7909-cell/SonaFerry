"""Resumable official-file transfer with byte ranges and final SHA-256 check."""
import concurrent.futures as cf
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1] / '.experiments/assets/xvc'
URL = 'https://huggingface.co/chenxie95/X-VC/resolve/9e54747d8c4d1ef544b903e2300a4ba040dcc126/xvc.pt'
SIZE = 5007756915
SHA256 = '1ba0ca3187d2a6753a1529db18c5490e5cb20c8874dc067b92935ff39cfed687'
CHUNK = 1024 * 1024
WORKERS = 48
_sessions = threading.local()

def transfer(index):
    if not hasattr(_sessions, 'http'):
        _sessions.http = requests.Session()
    first = index * CHUNK
    last = min(first + CHUNK, SIZE) - 1
    path = ROOT / 'parts' / f'{index:06d}.part'
    if path.is_file() and path.stat().st_size == last - first + 1:
        return path.stat().st_size
    for attempt in range(5):
        try:
            with _sessions.http.get(URL, headers={'Range': f'bytes={first}-{last}'},
                              timeout=(12, 25), stream=True) as response:
                response.raise_for_status()
                expected = f'bytes {first}-{last}/{SIZE}'
                if response.status_code != 206 or response.headers.get('Content-Range') != expected:
                    raise ValueError('Server did not honor the exact byte range')
                with path.with_suffix('.tmp').open('wb') as stream:
                    count = 0
                    for data in response.iter_content(64 * 1024):
                        count += len(data)
                        if count > last - first + 1:
                            raise ValueError('Unexpected range length')
                        stream.write(data)
                if count != last - first + 1:
                    raise ValueError('Incomplete range')
                os.replace(path.with_suffix('.tmp'), path)
                return count
        except (requests.RequestException, ValueError):
            if attempt == 4:
                raise
            time.sleep(min(1 + attempt, 4))

if __name__ == '__main__':
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / 'parts').mkdir(exist_ok=True)
    started = time.monotonic()
    initial = sum(p.stat().st_size for p in (ROOT / 'parts').glob('*.part'))
    count, failures, last_report = 0, [], 0.
    total_chunks = (SIZE + CHUNK - 1) // CHUNK
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = {pool.submit(transfer, i): i for i in range(total_chunks)}
        for future in cf.as_completed(jobs):
            try:
                count += future.result()
            except Exception as error:
                failures.append(dict(index=jobs[future], error_type=type(error).__name__, message=str(error)[:160]))
            now = time.monotonic()
            if now - last_report >= 10:
                status = dict(bytes=count, total_bytes=SIZE, percent=round(100 * count / SIZE, 2),
                    elapsed_seconds=round(now-started, 1),
                    transfer_mib_per_second=round(max(0, count-initial)/1024**2/max(1, now-started), 3),
                    failures=failures, completed=False)
                (ROOT / 'transfer-status.json').write_text(json.dumps(status, indent=2), encoding='utf-8')
                print(json.dumps({k:v for k,v in status.items() if k != 'failures'}), flush=True)
                last_report = now
    if failures:
        raise RuntimeError(f'{len(failures)} incomplete ranges. Retry to resume.')
    digest = hashlib.sha256()
    output = ROOT / 'xvc.pt.downloading'
    with output.open('wb') as target:
        for i in range(total_chunks):
            with (ROOT / 'parts' / f'{i:06d}.part').open('rb') as part:
                for data in iter(lambda: part.read(1024 * 1024), b''):
                    target.write(data)
                    digest.update(data)
    if digest.hexdigest() != SHA256 or output.stat().st_size != SIZE:
        raise RuntimeError('Official checkpoint integrity validation failed')
    os.replace(output, ROOT / 'xvc.pt')
    status.update(bytes=SIZE, percent=100., completed=True, sha256=digest.hexdigest())
    (ROOT / 'transfer-status.json').write_text(json.dumps(status, indent=2), encoding='utf-8')
    print('Verified official checkpoint', flush=True)
