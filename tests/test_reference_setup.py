"""Exercise the optional add-on installer without network, GPU, or audio devices."""
from io import BytesIO
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import setup_reference as setup


class ReferenceSetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dest = Path(folder.name) / 'X-VC'
        self.raw = b'print(1)\n'
        self.rows = {'model.py': (len(self.raw), hashlib.sha256(self.raw).hexdigest())}

    def archive(self, data):
        output = BytesIO()
        with zipfile.ZipFile(output, 'w') as archive:
            archive.writestr(setup.PREFIX + 'model.py', data)
            archive.writestr(setup.PREFIX + 'extra.py', b'error')
            archive.writestr(setup.PREFIX + '../escape', b'error')
        return output.getvalue()

    def test_only_extract_pinned_files_and_normalize_git_text(self):
        setup.install_source(self.dest, self.rows, self.archive(b'print(1)\r\n'))
        self.assertEqual([p.name for p in self.dest.iterdir()], ['model.py'])
        self.assertEqual((self.dest / 'model.py').read_bytes(), self.raw)
        self.assertFalse((self.dest.parent / 'escape').exists())

    def test_bad_download_leaves_no_live_directory(self):
        with self.assertRaisesRegex(ValueError, 'model.py'):
            setup.install_source(self.dest, self.rows, self.archive(b'print(2)\n'))
        self.assertFalse(self.dest.exists())

    def test_leave_existing_user_source_untouched(self):
        self.dest.mkdir()
        file = self.dest / 'model.py'
        file.write_bytes(b'user changes')
        with self.assertRaisesRegex(ValueError, 'X-VC'):
            setup.ensure_source(self.dest, self.rows, check=False)
        self.assertEqual(file.read_bytes(), b'user changes')

    def test_check_is_offline_and_never_creates_code(self):
        with patch.object(setup.urllib.request, 'urlopen') as net:
            with self.assertRaises(FileNotFoundError):
                setup.ensure_source(self.dest, self.rows, check=True)
            net.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_unfinished_environment_never_reports_ready(self):
        from voice_studio.xvc_mode import availability
        root = self.dest.parent
        env = root / '.experiments/xvc-env'
        python = env / 'Scripts/python.exe'
        python.parent.mkdir(parents=True)
        python.touch()
        paths = setup.XvcAssets.default(root)
        for path in [root/'src/voice_studio/xvc_worker_entry.py', *paths.required_paths().values()]:
            path.parent.mkdir(parents=True,exist_ok=True)
            path.touch()
        with patch('voice_studio.xvc_engine.CHECKPOINT_BYTES', 0):
            self.assertFalse(availability(root, engine_only=True)['ready'])
            (env/'import-verification.json').write_text('{}')
            with patch('importlib.metadata.version',return_value='2.13.0+cu130'):
                self.assertTrue(availability(root, engine_only=True)['ready'])
            with patch('importlib.metadata.version',return_value='2.13.0+cpu'):
                self.assertFalse(availability(root, engine_only=True)['ready'])

    def test_manifest_covers_source_and_license(self):
        rows, assets = setup.pinned_files(setup.XvcAssets.default(setup.ROOT))
        self.assertIn('models/codec/sac/model.py', rows)
        self.assertIn('LICENSE', rows)
        self.assertGreater(len(rows), 60)
        self.assertIn('glm-tokenizer/LICENSE', assets)
        self.assertIn('eres2net/pretrained_eres2net.ckpt', assets)
        self.assertEqual(assets['xvc/xvc.pt'][1], 5007756915)
