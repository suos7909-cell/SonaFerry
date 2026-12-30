"""Pinned small configuration and speaker files from upstream repositories."""
import hashlib
import json
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parents[1] / '.experiments/assets'
HF = 'https://huggingface.co/zai-org/glm-4-voice-tokenizer/resolve/a5f2404e63c84e92f5238908e1706316324ebafa/'
MS = 'https://modelscope.cn/models/iic/speech_eres2net_sv_en_voxceleb_16k/resolve/fc341bb386377fe12a6ef8f1a67deeceb3f24483/'
FILES = [
    ('glm-tokenizer/config.json', HF+'config.json', None),
    ('glm-tokenizer/preprocessor_config.json', HF+'preprocessor_config.json', None),
    ('glm-tokenizer/LICENSE', HF+'LICENSE', None),
    ('eres2net/configuration.json', MS+'configuration.json', 'bbd0c639f5c73325ad9f080d9f8866b613f739546216dc090eabe65ed0bbdd18'),
    ('eres2net/pretrained_eres2net.ckpt', MS+'pretrained_eres2net.ckpt', 'd8941f5952e31820173c8854562cb6d7897aaa58cd65c18f30d5a2e52d30847d'),
]

if __name__ == '__main__':
    manifest = []
    for relative, url, expected in FILES:
        path = ROOT / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        print('Fetching', relative, flush=True)
        if not path.is_file():
            with requests.get(url, timeout=(10,25), stream=True) as response:
                response.raise_for_status()
                with path.with_suffix(path.suffix+'.downloading').open('wb') as out:
                    for data in response.iter_content(65536):
                        out.write(data)
            path.with_suffix(path.suffix+'.downloading').replace(path)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if expected and digest != expected:
            raise ValueError('Official auxiliary checksum mismatch: '+relative)
        manifest.append(dict(path=relative, source=url, sha256=digest, bytes=path.stat().st_size))
        (ROOT / 'xvc-aux-manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
        print('Ready', relative, path.stat().st_size, flush=True)
