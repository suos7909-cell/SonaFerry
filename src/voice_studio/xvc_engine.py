"""Optional real X-VC inference, isolated from the existing RVC startup path.

No neural libraries are imported until the complete published assets pass their
integrity gates. The caller owns audio devices and the fixed-hop stream core.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np


CHECKPOINT_BYTES = 5007756915
CHECKPOINT_SHA256 = '1ba0ca3187d2a6753a1529db18c5490e5cb20c8874dc067b92935ff39cfed687'
SPEAKER_SHA256 = 'd8941f5952e31820173c8854562cb6d7897aaa58cd65c18f30d5a2e52d30847d'
SOURCE_REVISION = 'b11679abce9ab381263dafdf18c3478b9e8e8e70'
MODEL_REVISION = '9e54747d8c4d1ef544b903e2300a4ba040dcc126'
TOKENIZER_REVISION = 'a5f2404e63c84e92f5238908e1706316324ebafa'
PROVENANCE_SHA256 = '516c311e35e1349aa51ccc9cc5894b51f3d69a6edd6ca89a93d2cb47bdf2eab3'


def _sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@dataclass(frozen=True)
class XvcAssets:
    source_root: Path
    checkpoint: Path
    tokenizer_root: Path
    speaker_root: Path

    @property
    def manifest_path(self):
        return self.source_root.parents[1] / 'data/xvc-provenance.json'

    @classmethod
    def default(cls, root):
        root = Path(root).resolve()
        assets = root / '.experiments/assets'
        return cls(root / '.experiments/X-VC', assets / 'xvc/xvc.pt',
                   assets / 'glm-tokenizer', assets / 'eres2net')

    def required_paths(self):
        return dict(checkpoint=self.checkpoint,
            source_config=self.source_root / 'configs/xvc.yaml',
            source_model=self.source_root / 'models/codec/sac/model.py',
            source_forward=self.source_root / 'bins/infer_utils.py',
            tokenizer_config=self.tokenizer_root / 'config.json',
            tokenizer_preprocessor=self.tokenizer_root / 'preprocessor_config.json',
            speaker_config=self.speaker_root / 'configuration.json',
            speaker_checkpoint=self.speaker_root / 'pretrained_eres2net.ckpt',
            provenance_manifest=self.manifest_path)

    @staticmethod
    def _canonical_text(path, limit=2_097_152):
        # Git on Windows checks out CRLF. Python/YAML universal newlines are
        # equivalent; the manifest hashes the exact upstream LF text content.
        with path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Provenance text exceeds its bounded size')
        raw.decode('utf-8')
        return raw.replace(b'\r\n', b'\n')

    def verify_provenance(self):
        """Verify the pinned small source/configuration set without neural imports."""
        current = 'data/xvc-provenance.json'
        try:
            manifest_bytes = self._canonical_text(self.manifest_path, limit=65_536)
            digest = hashlib.sha256(manifest_bytes).hexdigest()
            if digest != PROVENANCE_SHA256:
                return dict(ready=False, reason='provenance_manifest_mismatch')
            manifest = json.loads(manifest_bytes)
            if (manifest.get('schema') != 'voxmod.xvc.provenance.v1'
                    or manifest.get('text_normalization') != 'utf8-crlf-to-lf'
                    or manifest.get('source_revision') != SOURCE_REVISION
                    or manifest.get('model_revision') != MODEL_REVISION
                    or manifest.get('tokenizer_revision') != TOKENIZER_REVISION):
                return dict(ready=False, reason='provenance_manifest_mismatch')
            roots = dict(source=self.source_root, tokenizer=self.tokenizer_root, speaker=self.speaker_root)
            expected_python = set()
            for row in manifest['files']:
                current = row['path']
                root = roots[row['scope']]
                path = root / current
                if not path.resolve().is_relative_to(root.resolve()):
                    return dict(ready=False, reason='provenance_path_invalid', path=current)
                if not path.is_file():
                    return dict(ready=False, reason='provenance_file_missing', path=current)
                data = self._canonical_text(path)
                if len(data) != row['bytes'] or hashlib.sha256(data).hexdigest() != row['sha256']:
                    return dict(ready=False, reason='provenance_file_mismatch', path=current)
                if row['scope'] == 'source' and current.endswith('.py'):
                    expected_python.add(current)
            # A new package __init__.py can execute even when all original
            # imported module files still match. Reject unlisted Python files.
            actual_python = {path.relative_to(self.source_root).as_posix()
                             for path in self.source_root.rglob('*.py') if path.is_file()}
            extra = sorted(actual_python - expected_python)
            if extra:
                return dict(ready=False, reason='unlisted_source_files', paths=extra)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return dict(ready=False, reason='provenance_read_failed', path=current, error=str(exc))
        return dict(ready=True, verified_source_revision=SOURCE_REVISION,
                    verified_tokenizer_revision=TOKENIZER_REVISION,
                    provenance_manifest_sha256=digest, text_normalization='utf8-crlf-to-lf',
                    verified_small_files=len(manifest['files']))

    def preflight(self):
        missing = [name for name, path in self.required_paths().items() if not path.is_file()]
        if missing:
            return dict(ready=False, reason='missing_assets', missing=missing)
        size = self.checkpoint.stat().st_size
        if size != CHECKPOINT_BYTES:
            return dict(ready=False, reason='incomplete_checkpoint', bytes=size,
                        expected_bytes=CHECKPOINT_BYTES)
        provenance = self.verify_provenance()
        if not provenance['ready']:
            return provenance
        digest = _sha256(self.checkpoint)
        if digest != CHECKPOINT_SHA256:
            return dict(ready=False, reason='checkpoint_hash_mismatch', sha256=digest)
        speaker_digest = _sha256(self.speaker_root / 'pretrained_eres2net.ckpt')
        if speaker_digest != SPEAKER_SHA256:
            return dict(ready=False, reason='speaker_hash_mismatch', sha256=speaker_digest)
        return dict(provenance, checkpoint_sha256=digest, speaker_sha256=speaker_digest,
                    source_revision=SOURCE_REVISION, model_revision=MODEL_REVISION)

    def require(self):
        result = self.preflight()
        if not result['ready']:
            raise FileNotFoundError('X-VC 组件尚未完整准备：' + json.dumps(result, ensure_ascii=False))
        return result


def validate_window(samples):
    if (not isinstance(samples, np.ndarray) or samples.dtype != np.dtype('float32')
            or samples.shape != (38400,) or not np.isfinite(samples).all()):
        raise ValueError('X-VC requires a finite mono float32 window of 38400 samples')
    return samples


class XvcEngine:
    """Strictly loaded fixed-reference CUDA engine, used by one owner thread.

    Input is preprocessed mono 16 kHz PCM. Each call returns the full 2.4 second
    converted window, including future context; XvcStream crops the live hop.
    Construction and conversion do not open microphones or change audio routes.
    """
    def __init__(self, assets: XvcAssets, reference: Path, device_index=0):
        self._proof = assets.require()
        reference = Path(reference)
        if not reference.is_file():
            raise FileNotFoundError('目标声音参考文件不存在')
        if type(device_index) is not int or device_index < 0:
            raise ValueError('X-VC requires an explicit CUDA device index')
        import torch
        import hydra
        import soundfile as sf
        from omegaconf import OmegaConf
        if not torch.cuda.is_available() or device_index >= torch.cuda.device_count():
            raise RuntimeError('X-VC 游戏实时模式需要可运行的 NVIDIA CUDA 显卡')
        info = sf.info(str(reference))
        if not .5 <= info.duration <= 30:
            raise ValueError('目标声音参考应为 0.5 至 30 秒')
        self._torch = torch
        self.device = torch.device('cuda', device_index)
        self._model = None
        self._closed = False
        self.completed_windows = 0
        self.last_completed_ms = None
        torch.set_num_threads(1)
        # Numerical baseline first. Later precision changes require their own
        # completed-output comparison and cannot substitute for listening.
        if hasattr(torch.backends.cuda.matmul, 'fp32_precision'):
            torch.backends.cuda.matmul.fp32_precision = 'ieee'
            torch.backends.cudnn.conv.fp32_precision = 'ieee'
            torch.backends.cudnn.rnn.fp32_precision = 'ieee'
        else:
            torch.backends.cuda.matmul.allow_tf32 = False
            torch.backends.cudnn.allow_tf32 = False
        source = str(assets.source_root.resolve())
        if source not in sys.path:
            sys.path.insert(0, source)
        from bins.infer_utils import precompute_conditions, run_stream_chunk_forward
        from models.codec.sac.utils import process_audio

        cfg = OmegaConf.load(assets.source_root / 'configs/xvc.yaml')
        gen = cfg.model.generator
        published = json.loads((assets.tokenizer_root / 'config.json').read_text(encoding='utf-8'))
        # The official full generator includes these frozen weights. Construct
        # the exact encoder and strictly restore it from that verified generator,
        # avoiding duplicate external weights and their extra initialization.
        gen.semantic_encoder.encoder.config = OmegaConf.create(dict(published,
            _target_='models.codec.sac.third_party.hf_whisper.configuration_whisper.WhisperVQConfig'))
        gen.semantic_encoder.encoder.from_pretrained = None
        gen.semantic_encoder.cfg.local_ckpt = str(assets.tokenizer_root)
        gen.speaker_encoder.pretrained_dir = str(assets.speaker_root)
        model = hydra.utils.instantiate(gen)
        state = torch.load(assets.checkpoint, map_location='cpu', weights_only=True, mmap=True)
        result = model.load_state_dict(state['generator'], strict=True)
        if result.missing_keys or result.unexpected_keys:
            raise RuntimeError('X-VC 检查点未能完整加载')
        del state
        model.remove_weight_norm()
        model.eval().to(self.device)
        target = process_audio(str(reference), cfg, 1280)
        if not np.isfinite(target).all() or np.max(np.abs(target)) < 1e-5:
            raise ValueError('目标参考为空、无效或静音')
        target_tensor = torch.from_numpy(target).reshape(1, 1, -1).to(self.device)
        with torch.inference_mode():
            speaker, frame = precompute_conditions(model, target_tensor, target_tensor)
        self._speaker, self._frame = speaker, frame
        self._reference = dict(path=str(reference.resolve()), sha256=_sha256(reference),
                               seconds=float(info.duration))
        self._forward = run_stream_chunk_forward
        # Speaker analysis and training-only heads are not needed during gaming.
        model.speaker_encoder = None
        model.speaker_predictor = None
        model.semantic_decoder = None
        self._model = model
        del target_tensor
        torch.cuda.synchronize(self.device)
        torch.cuda.empty_cache()
        self._proof.update(strict_state_load=True, missing_tensors=[], unexpected_tensors=[],
                           semantic_weights_source='official_xvc_generator')

    def convert_window(self, samples):
        if self._closed or self._model is None:
            raise RuntimeError('X-VC engine is closed')
        validate_window(samples)
        torch = self._torch
        started = time.perf_counter()
        tensor = torch.from_numpy(np.ascontiguousarray(samples)).reshape(1, 1, -1).to(self.device)
        with torch.inference_mode():
            output = self._forward(self._model, tensor, self._speaker, self._frame)
        if tuple(output.shape) != (1, 1, 38400):
            raise ValueError('X-VC 模型输出长度不匹配')
        audio = output.detach().float().cpu().numpy()[0, 0].copy()
        validate_window(audio)
        self.last_completed_ms = (time.perf_counter() - started) * 1000
        self.completed_windows += 1
        return audio

    def snapshot(self):
        torch = self._torch
        return dict(engine='xvc', device=str(self.device), device_name=torch.cuda.get_device_name(self.device),
            precision='float32_ieee', torch_version=str(torch.__version__), cuda_version=torch.version.cuda,
            asset_proof=self._proof, reference=self._reference, completed_windows=self.completed_windows,
            last_completed_window_ms=self.last_completed_ms,
            timing_scope='completed_pcm_window_including_device_readback',
            allocated_bytes=torch.cuda.memory_allocated(self.device),
            peak_allocated_bytes=torch.cuda.max_memory_allocated(self.device),
            reserved_bytes=torch.cuda.memory_reserved(self.device), closed=self._closed,
            actual_game_coload_verified=False, listening_accepted=False, physical_latency_verified=False)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._model = self._speaker = self._frame = None
        self._torch.cuda.empty_cache()
