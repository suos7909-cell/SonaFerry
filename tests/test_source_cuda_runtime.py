"""CUDA source components require demonstrated CUDA capability, never CPU fallback."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from voice_studio.runtime import RuntimeRegistry
from voice_studio import runtime


class SourceCudaRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='voxmod-source-cuda-')
        self.environment = patch.dict(os.environ, {'VOICE_STUDIO_USER_DATA': self.temp.name})
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def test_verified_cuda_source_supports_explicit_cuda13_and_auto(self):
        with patch('voice_studio.runtime.source_cuda_ready', side_effect=lambda root, python, major: major == 13, create=True):
            registry = RuntimeRegistry()
            cuda = registry.select('cuda13', ['NVIDIA GeForce RTX 4080 SUPER'])
            self.assertTrue(cuda.source_development)
            self.assertEqual('cuda13', cuda.backend)
            self.assertEqual(cuda, registry.select('auto', ['NVIDIA GeForce RTX 4080 SUPER']))
            self.assertEqual('cpu', registry.select('cpu', ['']).backend)
            registry.save()
        saved = json.loads((Path(self.temp.name) / 'runtime-config.json').read_text(encoding='utf-8'))
        self.assertFalse(any(Path(row['root']).resolve() == ROOT for row in saved['components']))

    def test_unavailable_cuda_is_not_published_or_replaced_by_cpu(self):
        with patch('voice_studio.runtime.source_cuda_ready', return_value=False, create=True):
            registry = RuntimeRegistry()
            with self.assertRaises(FileNotFoundError):
                registry.select('cuda13', ['NVIDIA GeForce RTX 4080 SUPER'])
            self.assertEqual('cpu', registry.select('cpu', ['']).backend)
            self.assertEqual('cpu', registry.select('auto', ['NVIDIA GeForce RTX 4080 SUPER']).backend)

    def test_cuda_source_becomes_unavailable_when_capability_is_rejected(self):
        with patch('voice_studio.runtime.source_cuda_ready', side_effect=lambda root, python, major: major == 13, create=True):
            component = RuntimeRegistry().select('cuda13', ['NVIDIA RTX 4080 SUPER'])
        with patch('voice_studio.runtime.source_cuda_ready', return_value=False, create=True):
            self.assertFalse(component.available)

    def test_cuda_probe_requires_successful_finite_matching_tensor_readback(self):
        valid = dict(available=True, cuda_version='13.0', tensor_device='cuda:0',
                     finite=True, value=8.0)
        for changes in ({'available': False}, {'cuda_version': '12.8'}, {'tensor_device': 'cpu'},
                        {'finite': False}, {'value': 0.0}):
            with self.subTest(changes=changes):
                runtime._source_cuda_probe.cache_clear()
                result = SimpleNamespace(returncode=0, stdout=json.dumps({**valid, **changes}))
                with patch('subprocess.run', return_value=result):
                    self.assertFalse(runtime.source_cuda_ready(ROOT, Path(sys.executable), 13))
        runtime._source_cuda_probe.cache_clear()
        with patch('subprocess.run', return_value=SimpleNamespace(returncode=0, stdout=json.dumps(valid))) as run:
            self.assertTrue(runtime.source_cuda_ready(ROOT, Path(sys.executable), 13))
            self.assertTrue(runtime.source_cuda_ready(ROOT, Path(sys.executable), 13))
            self.assertEqual(1, run.call_count)
            command = run.call_args.args[0]
            self.assertEqual(str(Path(sys.executable)), command[0])
            self.assertEqual(['-I', '-B', '-c'], command[1:4])
            self.assertLessEqual(run.call_args.kwargs['timeout'], 20)
            if os.name == 'nt':
                self.assertTrue(run.call_args.kwargs['creationflags'] & subprocess.CREATE_NO_WINDOW)
        runtime._source_cuda_probe.cache_clear()

    def test_cuda_probe_timeout_and_nonzero_exit_do_not_advertise_readiness(self):
        for failure in (subprocess.TimeoutExpired('cuda probe', 20),
                        SimpleNamespace(returncode=1, stdout='{}'),
                        SimpleNamespace(returncode=0, stdout='not json')):
            runtime._source_cuda_probe.cache_clear()
            kwargs = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
            with self.subTest(failure=failure), patch('subprocess.run', **kwargs):
                self.assertFalse(runtime.source_cuda_ready(ROOT, Path(sys.executable), 13))
        runtime._source_cuda_probe.cache_clear()


if __name__ == '__main__':
    unittest.main()
