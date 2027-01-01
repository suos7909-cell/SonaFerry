"""Use real FAISS files and an optional local RVC checkpoint, without network or hardware."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'engine'), str(ROOT/'src')]

try:
    import faiss
except ImportError:
    faiss = None


@unittest.skipIf(faiss is None, 'optional faiss-cpu')
class IndexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'语音.index'
        self.threads = faiss.omp_get_max_threads()
        self.addCleanup(faiss.omp_set_num_threads, self.threads)
        faiss.omp_set_num_threads(1)

    def create(self, d=256, kind='IVF4,Flat'):
        points = np.random.default_rng(9).normal(size=(220,d)).astype('f')
        index = faiss.index_factory(d, kind)
        index.train(points)
        index.add(points)
        self.path.write_bytes(faiss.serialize_index(index).tobytes())
        return points, index

    def test_flat_and_ivf_preserve_query_results_and_never_load_untrusted_faiss_data(self):
        from infer.rvc_index import load_feature_index
        for d, kind in [(256,'IVF4,Flat'),(768,'Flat'),(768,'IVF4,Flat')]:
            points, index = self.create(d,kind)
            with patch.object(faiss, 'read_index', side_effect=AssertionError), \
                 patch.object(faiss, 'deserialize_index', side_effect=AssertionError):
                loaded, features = load_feature_index(self.path, d)
            x = points[10:15]
            observed, ids = loaded.search(x, 8)
            expected, old_ids = index.search(x, 8)
            self.assertEqual(loaded.ntotal, 220)
            np.testing.assert_allclose(observed, expected, rtol=1e-5)
            np.testing.assert_array_equal(features[ids], points[old_ids])

    def test_reject_dimension_mismatch_empty_malformed_trailing_and_non_finite(self):
        from infer.rvc_index import load_feature_index
        points, index = self.create()
        with self.assertRaisesRegex(ValueError,'维度'):
            load_feature_index(self.path,768)
        blob = self.path.read_bytes()
        for invalid in [blob[:30], blob[:192], blob[:-1], blob+b'x', b'IwPQ'+blob[4:],
                        blob[:8] + b'\xff'*8 + blob[16:],
                        blob[:37] + b'\xff'*8 + blob[45:]]:
            self.path.write_bytes(invalid)
            with self.assertRaises(ValueError):
                load_feature_index(self.path,256)
        for n in (0,3,40):
            index = faiss.IndexFlatL2(256)
            points[0,0] = np.nan
            index.add(points[:n])
            self.path.write_bytes(faiss.serialize_index(index).tobytes())
            with self.assertRaises(ValueError):
                load_feature_index(self.path,256)

    def test_sparse_buckets_do_not_disable_retrieval_for_the_entire_block(self):
        from infer.rvc_index import retrieve
        values = np.arange(20,dtype='f').reshape(10,2)
        index = faiss.IndexFlatL2(2)
        index.add(values[:2])
        result = retrieve(index, values, values[:2])
        np.testing.assert_array_equal(result, values[:2])


class CheckpointTests(unittest.TestCase):
    def test_corrupt_checkpoint_is_rejected_before_constructing_model(self):
        from voice_studio.rvc_checkpoint import inspect_checkpoint
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)/'broken.pth'
            p.write_bytes(b'Training log')
            with self.assertRaisesRegex(ValueError,'RVC'):
                inspect_checkpoint(p)

    @unittest.skipUnless(any((ROOT/'data/models').glob('*.pth')), 'local starters absent')
    def test_real_weights_are_validated_including_architecture_and_finite_tensors(self):
        import torch
        from voice_studio.rvc_checkpoint import inspect_checkpoint, validate_layout
        path = next((ROOT/'data/models').glob('0b26f0*.pth'),None)
        if not path:
            self.skipTest('starter absent')
        info = inspect_checkpoint(path)
        self.assertEqual((info['version'],info['sample_rate'],info['dimension']),('v2',40000,768))
        source = torch.load(path,map_location='cpu',weights_only=True)
        self.assertEqual(validate_layout(source)['dimension'],768)
        for item in [dict(source, version='v1'),dict(source,config=[0]*18),
                     dict(source, weight={}),dict(source,config=source['config'][:-1]+[1234]),
                     dict(source,config=source['config'][:13]+[999999999]+source['config'][14:])]:
            with self.assertRaises(ValueError):
                validate_layout(item)
        source['weight']['emb_g.weight'][0,0] = float('nan')
        with self.assertRaises(ValueError):
            validate_layout(source)
