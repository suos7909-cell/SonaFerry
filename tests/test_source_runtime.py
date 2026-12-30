"""Source launch regression tests; probes enumerate devices without opening audio."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import replace

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from PySide6.QtCore import QCoreApplication, QEventLoop, QProcess, QTimer
from PySide6.QtWidgets import QApplication
from voice_studio.bridge import WorkerBridge
from voice_studio.runtime import RuntimeRegistry


class SourceRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='voxmod-source-test-')
        self.environment = patch.dict(os.environ, {'VOICE_STUDIO_USER_DATA': self.temp.name})
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp.cleanup()

    def source_component(self):
        registry = RuntimeRegistry()
        try:
            component = registry.select('cpu', [''])
        except FileNotFoundError as error:
            self.fail('Installed source dependencies must provide a real worker: ' + str(error))
        return registry, component

    def test_existing_venv_and_repository_assets_are_available_to_source_launch(self):
        registry, component = self.source_component()
        self.assertTrue(component.source_development)
        self.assertTrue(component.available)
        self.assertEqual(ROOT / 'assets', registry.assets)
        self.assertEqual(Path(sys.prefix).resolve(), component.python.resolve().parents[1])
        self.assertFalse(component.packaged_test_worker)
        self.assertTrue(registry.select('auto', ['']).available)

    def test_missing_dependencies_do_not_publish_a_ready_source_worker(self):
        with patch('importlib.util.find_spec', return_value=None):
            registry = RuntimeRegistry()
            self.assertFalse(any(getattr(c, 'source_development', False) and c.available for c in registry.components))
            with self.assertRaises(FileNotFoundError):
                registry.select('cpu', [''])

    def test_frozen_and_protected_distributions_never_adopt_source_worker(self):
        for frozen, protected in [(True, False), (False, True)]:
            with self.subTest(frozen=frozen, protected=protected), \
                    patch.object(sys, 'frozen', frozen, create=True), \
                    patch('voice_studio.runtime.app_root', return_value=ROOT), \
                    patch('voice_studio.security_mode.protected_local', return_value=protected):
                registry = RuntimeRegistry()
                self.assertFalse(any(getattr(c, 'source_development', False) for c in registry.components))

    def test_source_launch_uses_existing_isolated_python_entry(self):
        _, component = self.source_component()
        bridge = WorkerBridge()
        bridge._configure_process(component)
        self.assertEqual(str(component.python), bridge.process.program())
        self.assertEqual(['-I', '-B', '-u', str(ROOT / 'src/voice_studio/worker_entry.py'),
                          '--app-root', str(ROOT)], bridge.process.arguments())
        self.assertEqual(str(ROOT), bridge.process.workingDirectory())

    def test_source_worker_cannot_be_reused_by_protected_launcher(self):
        _, component = self.source_component()
        bridge = WorkerBridge()
        with patch('voice_studio.security_mode.protected_local', return_value=True):
            with self.assertRaisesRegex(RuntimeError, '源码'):
                bridge._configure_process(component)

    def test_source_component_is_not_saved_as_a_packaged_runtime(self):
        registry, _ = self.source_component()
        registry.save()
        saved = json.loads((Path(self.temp.name) / 'runtime-config.json').read_text(encoding='utf-8'))
        self.assertTrue(saved['components'])
        self.assertFalse(any(Path(c['root']).resolve() == ROOT for c in saved['components']))
        self.assertFalse(any('source_development' in c or 'source_python' in c for c in saved['components']))

    def test_locating_an_embedded_cpu_runtime_replaces_source_only_metadata(self):
        registry, _ = self.source_component()
        embedded = Path(self.temp.name) / 'embedded-cpu'
        (embedded / 'runtime/Lib/site-packages/torch').mkdir(parents=True)
        (embedded / 'runtime/python.exe').touch()
        registry.save_root('cpu', embedded)
        chosen = next(c for c in registry.components if c.id == 'cpu')
        self.assertFalse(chosen.source_development)
        self.assertIsNone(chosen.source_python)
        self.assertEqual(embedded.resolve(), chosen.root)
        self.assertEqual(chosen, registry.select('cpu', ['']))
        saved = json.loads((Path(self.temp.name) / 'runtime-config.json').read_text(encoding='utf-8'))
        self.assertEqual(str(embedded.resolve()), next(c['root'] for c in saved['components'] if c['id'] == 'cpu'))

    def test_explicitly_unverified_source_component_is_not_ready(self):
        _, component = self.source_component()
        pending = replace(component, resources_verified=False)
        self.assertFalse(pending.available)
        with self.assertRaisesRegex(RuntimeError, '源码'):
            WorkerBridge()._configure_process(pending)

    def test_failed_embedded_runtime_save_preserves_the_working_source_selection(self):
        registry, source = self.source_component()
        components = list(registry.components)
        configured = list(registry._configured_components)
        embedded = Path(self.temp.name) / 'embedded-cpu'
        (embedded / 'runtime/Lib/site-packages/torch').mkdir(parents=True)
        (embedded / 'runtime/python.exe').touch()
        with patch('voice_studio.runtime.atomic_json', side_effect=OSError('disk unavailable')):
            with self.assertRaisesRegex(OSError, 'disk unavailable'):
                registry.save_root('cpu', embedded)
        self.assertEqual(components, registry.components)
        self.assertEqual(configured, registry._configured_components)
        self.assertIs(source, registry.select('cpu', ['']))
        self.assertTrue(source.available)
        self.assertFalse((Path(self.temp.name) / 'runtime-config.json').exists())

    def test_real_source_worker_probe_and_exit_use_the_json_protocol(self):
        _, component = self.source_component()
        bridge = WorkerBridge()
        bridge._configure_process(component)
        result = subprocess.run([bridge.process.program(), *bridge.process.arguments()],
                                input='{"command":"probe"}\n{"command":"exit"}\n',
                                cwd=bridge.process.workingDirectory(), capture_output=True,
                                text=True, encoding='utf-8', timeout=40)
        self.assertEqual(0, result.returncode, result.stderr[-2000:])
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual('ready', events[0]['event'])
        self.assertFalse([e for e in events if e['event'] == 'error'], events)
        probe = next(e for e in events if e['event'] == 'probe')
        self.assertIsInstance(probe['devices'], list)
        self.assertFalse(probe['device_summary']['audio_opened'])

    def test_qprocess_worker_bridge_receives_probe_and_closes_cleanly(self):
        _, component = self.source_component()
        bridge = WorkerBridge()
        events, failures = [], []
        loop = QEventLoop()
        bridge.message.connect(lambda event: (events.append(event), loop.quit() if event['event'] == 'probe' else None))
        bridge.failed.connect(lambda error: (failures.append(error), loop.quit()))
        bridge.request(component, {'command': 'probe'})
        QTimer.singleShot(40000, loop.quit)
        loop.exec()
        bridge.close()
        self.assertFalse(failures)
        self.assertTrue(any(e['event'] == 'probe' for e in events), events)
        self.assertEqual(QProcess.NotRunning, bridge.process.state())
        self.assertEqual(0, bridge.process.exitCode())


if __name__ == '__main__':
    unittest.main()
