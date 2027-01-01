"""Network-free checks for the public launcher's download and resume behavior."""
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = spec_from_file_location('setup_windows', Path(__file__).resolve().parents[1] / 'scripts/setup_windows.py')
setup = module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class Response(BytesIO):
    def __init__(self, data, offset=None):
        super().__init__(data)
        self.status = 200 if offset is None else 206
        self.headers = {} if offset is None else {'Content-Range': f'bytes {offset}-{offset+len(data)-1}/{offset+len(data)}'}


class PublicSetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.target = Path(folder.name) / 'voice.pth'
        self.part = self.target.with_suffix('.pth.part')
        self.data = b'public-voice-test'
        self.row = ['unit/test', 'test', 'example', len(self.data), hashlib.sha256(self.data).hexdigest()]

    def test_new_install_chooses_cpu_without_compatible_driver(self):
        with patch.object(setup.importlib.metadata, 'version',
                          side_effect=setup.importlib.metadata.PackageNotFoundError):
            with patch.object(setup, 'cuda_supported', return_value=False):
                self.assertIn('requirements-windows-cpu.txt', setup.select_requirements())
            with patch.object(setup, 'cuda_supported', return_value=True):
                self.assertIn('requirements-worker-cuda.txt', setup.select_requirements())

    def test_reuse_existing_environment_and_explicit_switch(self):
        for installed, expected in [('2.13.0+cpu', 'requirements-windows-cpu.txt'),
                                    ('2.13.0+cu130', 'requirements-worker-cuda.txt')]:
            with self.subTest(installed=installed), patch.object(
                    setup.importlib.metadata, 'version', return_value=installed):
                self.assertIn(expected, setup.select_requirements())
                self.assertIn('requirements-windows-cpu.txt', setup.select_requirements(cpu=True))
                self.assertIn('requirements-worker-cuda.txt', setup.select_requirements(cuda=True))

    def test_pinned_windows_wheels_can_be_used_after_interrupted_install(self):
        for requirements, suffix in [(setup.CPU_REQUIREMENTS, '+cpu'), (setup.GPU_REQUIREMENTS, '+cu130')]:
            with patch.object(setup, 'ROOT', self.target.parent), patch.object(setup, 'download') as fetch:
                wheels = setup.torch_wheels(requirements)
                self.assertEqual(len(wheels), 2)
                self.assertTrue(all(suffix in p.name and p.suffix == '.whl' for p in wheels))
                self.assertEqual(fetch.call_count, 2)
                for call in fetch.call_args_list:
                    path, url, size, digest, _ = call.args
                    self.assertIn('pytorch.org/whl/', url)
                    self.assertGreater(size, 300000)
                    self.assertEqual(len(digest), 64)
                    self.assertTrue(path.is_relative_to(self.target.parent))

    def test_resumes_only_missing_bytes(self):
        self.part.write_bytes(self.data[:5])
        with patch.object(setup.urllib.request, 'urlopen', return_value=Response(self.data[5:], 5)) as net:
            setup.fetch(self.target, self.row)
        self.assertEqual(net.call_args.args[0].get_header('Range'), f'bytes=5-{len(self.data)-1}')
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertFalse(self.part.exists())

    def test_partial_content_with_http_ok_keeps_previous_bytes(self):
        self.part.write_bytes(self.data[:5])
        reply = Response(self.data[5:], 5)
        reply.status = 200  # ModelScope returns a valid Content-Range with 200.
        with patch.object(setup.urllib.request, 'urlopen', return_value=reply):
            setup.fetch(self.target, self.row)
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_server_may_restart_from_zero(self):
        self.part.write_bytes(b'bad')
        with patch.object(setup.urllib.request, 'urlopen', return_value=Response(self.data)):
            setup.fetch(self.target, self.row)
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_bad_checksum_never_replaces_existing_file(self):
        self.target.write_bytes(b'previous')
        with patch.object(setup.urllib.request, 'urlopen', side_effect=lambda *a, **k: Response(b'!' * len(self.data))):
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                setup.fetch(self.target, self.row)
        self.assertEqual(self.target.read_bytes(), b'previous')

    def test_check_never_calls_network(self):
        with patch.object(setup.urllib.request, 'urlopen') as net:
            with self.assertRaises(ValueError):
                setup.fetch(self.target, self.row, check=True)
            self.target.write_bytes(self.data)
            setup.fetch(self.target, self.row, check=True)
            net.assert_not_called()
