"""Asset and input gates for the optional X-VC engine; no model/device needed."""
from pathlib import Path
import json
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from voice_studio.xvc_engine import XvcAssets, validate_window


class XvcAssetTests(unittest.TestCase):
    def test_missing_assets_fail_before_any_neural_import_or_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            assets = XvcAssets.default(Path(folder))
            report = assets.preflight()
            self.assertFalse(report['ready'])
            self.assertEqual(report['reason'], 'missing_assets')
            self.assertIn('checkpoint', report['missing'])
            with self.assertRaisesRegex(FileNotFoundError, 'X-VC'):
                assets.require()

    def test_download_fragment_cannot_be_used_as_a_complete_model(self):
        with tempfile.TemporaryDirectory() as folder:
            assets = XvcAssets.default(Path(folder))
            for path in assets.required_paths().values():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'partial')
            report = assets.preflight()
            self.assertFalse(report['ready'])
            self.assertEqual(report['reason'], 'incomplete_checkpoint')
            self.assertEqual(report['bytes'], 7)

    def test_default_assets_are_resolved_from_explicit_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            assets = XvcAssets.default(Path(folder))
            self.assertEqual(assets.source_root, Path(folder)/'.experiments/X-VC')
            self.assertEqual(assets.checkpoint, Path(folder)/'.experiments/assets/xvc/xvc.pt')


class XvcWindowValidationTests(unittest.TestCase):
    def test_accepts_exact_finite_owned_float32_window(self):
        window = np.zeros(38400, dtype=np.float32)
        self.assertIs(validate_window(window), window)

    def test_rejects_missing_short_multichannel_or_nonfinite_window(self):
        inputs = [None, np.zeros(38399, dtype=np.float32), np.zeros((1,1,38400),dtype=np.float32),
                  np.zeros(38400,dtype=np.float64), np.full(38400,np.nan,dtype=np.float32),
                  np.full(38400,np.inf,dtype=np.float32)]
        for value in inputs:
            with self.subTest(shape=getattr(value,'shape',None)):
                with self.assertRaises(ValueError):
                    validate_window(value)


class XvcProvenanceTests(unittest.TestCase):
    """Real small-file identity checks; fixtures never load model parameters."""
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        manifest = self.root / 'data/xvc-provenance.json'
        self.assertTrue(manifest.is_file(), 'Pinned inference provenance is missing')
        self.assertTrue(callable(getattr(XvcAssets, 'verify_provenance', None)), 'Source verification is missing')
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.assets = XvcAssets.default(Path(self.temp.name))
        self.original = XvcAssets.default(self.root)
        if not self.original.source_root.is_dir():
            self.skipTest('External X-VC checkout is optional and is not redistributed')
        self.manifest = json.loads(manifest.read_text(encoding='utf-8'))
        self.assets.manifest_path.parent.mkdir(parents=True)
        shutil.copyfile(manifest, self.assets.manifest_path)
        self.roots = {'source': self.assets.source_root, 'tokenizer': self.assets.tokenizer_root,
                      'speaker': self.assets.speaker_root}
        original_roots = {'source': self.original.source_root, 'tokenizer': self.original.tokenizer_root,
                          'speaker': self.original.speaker_root}
        for row in self.manifest['files']:
            target = self.roots[row['scope']] / row['path']
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original_roots[row['scope']] / row['path'], target)

    def test_fixed_real_small_files_verify_exact_source_and_tokenizer_revisions(self):
        result = self.assets.verify_provenance()
        self.assertTrue(result['ready'], result)
        self.assertEqual(result['verified_source_revision'], 'b11679abce9ab381263dafdf18c3478b9e8e8e70')
        self.assertEqual(result['verified_tokenizer_revision'], 'a5f2404e63c84e92f5238908e1706316324ebafa')

    def test_same_length_code_or_configuration_change_is_rejected(self):
        for scope, relative in [('source', 'models/codec/sac/modules/semantic_encoder.py'),
                                ('source', 'configs/xvc.yaml'), ('tokenizer', 'config.json'),
                                ('tokenizer', 'preprocessor_config.json'), ('speaker', 'configuration.json')]:
            path = self.roots[scope] / relative
            original = path.read_bytes()
            path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            with self.subTest(path=relative):
                result = self.assets.verify_provenance()
                self.assertFalse(result['ready'])
                self.assertEqual(result['reason'], 'provenance_file_mismatch')
                self.assertEqual(result['path'], relative)
                self.assertNotIn('verified_source_revision', result)
            path.write_bytes(original)

    def test_missing_or_unlisted_python_source_cannot_claim_fixed_revision(self):
        extra = self.assets.source_root / 'models/__init__.py'
        extra.write_text('raise RuntimeError("not the fixed source")\n', encoding='utf-8')
        result = self.assets.verify_provenance()
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'unlisted_source_files')
        self.assertIn('models/__init__.py', result['paths'])
        extra.unlink()
        (self.assets.source_root / 'utils/log.py').unlink()
        result = self.assets.verify_provenance()
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'provenance_file_missing')

    def test_manifest_itself_is_pinned_and_windows_line_endings_are_equivalent(self):
        raw = self.assets.manifest_path.read_bytes()
        self.assets.manifest_path.write_bytes(raw.replace(b'\n', b'\r\n'))
        self.assertTrue(self.assets.verify_provenance()['ready'])
        self.assets.manifest_path.write_bytes(raw.replace(b'"sha256"', b'"sha257"', 1))
        result = self.assets.verify_provenance()
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'provenance_manifest_mismatch')

    def test_source_lf_and_crlf_verify_identically(self):
        path = self.assets.source_root / 'bins/infer_utils.py'
        raw = path.read_bytes().replace(b'\r\n', b'\n')
        path.write_bytes(raw)
        self.assertTrue(self.assets.verify_provenance()['ready'])
        path.write_bytes(raw.replace(b'\n', b'\r\n'))
        self.assertTrue(self.assets.verify_provenance()['ready'])

    def test_preflight_checks_small_source_before_large_checkpoint_hash(self):
        # These two files are explicit unit fixtures, never actual model proof.
        for name in ('checkpoint', 'speaker_checkpoint'):
            path = self.assets.required_paths()[name]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'fixture')
        path = self.assets.source_root / 'bins/infer_utils.py'
        path.write_bytes(path.read_bytes() + b'\n# changed\n')
        with patch('voice_studio.xvc_engine.CHECKPOINT_BYTES', 7), \
                patch('voice_studio.xvc_engine._sha256', side_effect=AssertionError('Large model hash must not run')):
            result = self.assets.preflight()
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'provenance_file_mismatch')


if __name__ == '__main__':
    unittest.main()
