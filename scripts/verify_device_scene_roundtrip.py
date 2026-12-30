"""Opt-in Windows/WebChannel test; always restore the recorded system defaults."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--run-windows-roundtrip', action='store_true')
    args = parser.parse_args()
    if not args.run_windows_roundtrip:
        parser.error('Explicit --run-windows-roundtrip required; this test changes and restores Windows defaults.')
    output = ROOT / 'docs/verification/device-scenes'
    output.mkdir(parents=True, exist_ok=True)
    test_root = output / 'userdata'
    test_root.mkdir(exist_ok=True)
    if (test_root / 'audio-scene-backup.json').exists():
        raise RuntimeError('Prior recovery journal exists; restore it before starting another test.')
    actual_root = Path(os.environ['LOCALAPPDATA']) / 'VoiceStudio'
    for name in ('settings.json', 'preview-output.json', 'audio-route-selection.json', 'components.json'):
        if (actual_root / name).exists():
            shutil.copy2(actual_root / name, test_root / name)
    os.environ['VOICE_STUDIO_USER_DATA'] = str(test_root)
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from voice_studio.audio_scenes import AudioSceneController
    from voice_studio.device_scenes_ui import SceneAppPreferences
    from voice_studio.ui import MainWindow
    from voice_studio.web_studio import install_web_studio
    from voice_studio.domain import atomic_json
    from voice_studio.routing import WindowsAudio
    default_writes = []
    original_set_default = WindowsAudio.set_default
    def logged_set_default(audio, endpoint, role):
        before_write = audio.defaults()
        try:
            return original_set_default(audio, endpoint, role)
        finally:
            default_writes.append(dict(endpoint=endpoint, role=role, before=before_write, after=audio.defaults()))
    WindowsAudio.set_default = logged_set_default
    controller = AudioSceneController(root=test_root)
    original = controller.inventory()
    atomic_json(output / 'original-windows-defaults.json', original)
    app = QApplication.instance() or QApplication([])
    window = MainWindow(auto_probe=False)
    view = install_web_studio(window)
    window.resize(1380, 1000)
    window.show()
    report = dict(original=original['defaults'], steps=[], default_writes=default_writes)

    def spin(predicate, seconds=20):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            time.sleep(.01)
        raise TimeoutError('Qt/device operation timed out')

    def js(code):
        result = []
        view.page().runJavaScript(code, lambda value: result.append(value))
        spin(lambda: bool(result))
        return result[0]

    def settle():
        spin(lambda: window.device_scenes.job is None)
        window.web_bridge.push(force=True)
        app.processEvents()

    try:
        spin(lambda: window.web_bridge.ready)
        window.show_page(3)
        settle()
        assert window.device_scenes.state['loaded'], window.device_scenes.state
        rows = original['endpoints']
        headset_out = next(r for r in rows if r['flow'] == 0 and r['classification'] == 'physical' and 'XIBERIA' in r['name'])
        headset_in = next(r for r in rows if r['flow'] == 1 and r['classification'] == 'physical' and 'XIBERIA' in r['name'])
        display = next(r for r in rows if r['flow'] == 0 and r['classification'] == 'physical' and 'LG ULTRAFINE' in r['name'])
        before = SceneAppPreferences(test_root).snapshot()
        for scene_id, output_device in [('game', headset_out), ('daily', display)]:
            code = '''(() => { const id=ID, values=VALUES; for(const [key,value] of Object.entries(values)){const el=document.querySelector(`[data-scene-id="${id}"][data-scene-field="${key}"]`);if(!el)throw Error('missing selector');el.value=value;el.dispatchEvent(new Event('change',{bubbles:true}));}document.querySelector(`[data-scene-save="${id}"]`).click();return true})()'''
            code = code.replace('ID', json.dumps(scene_id), 1).replace('VALUES', json.dumps(dict(input_endpoint_id=headset_in['id'], playback_endpoint_id=output_device['id'])), 1)
            assert js(code)
            spin(lambda: window.device_scenes.job is not None or window.device_scenes.state.get('active_scene') == scene_id)
            settle()
            actual = controller.inventory()['defaults']
            assert all(actual[f'0:{r}'] == output_device['id'] and actual[f'1:{r}'] == headset_in['id'] for r in range(3)), window.device_scenes.state
            report['steps'].append(dict(action='save_apply', scene=scene_id, defaults=actual, status=window.device_scenes.state['message']))
        assert js("document.querySelector('[data-scene-apply=game]').click();true")
        spin(lambda: window.device_scenes.job is not None or window.device_scenes.state.get('active_scene') == 'game')
        settle()
        assert controller.summary()['active_scene'] == 'game'
        journal = json.loads((test_root / 'audio-scene-backup.json').read_text(encoding='utf-8'))
        assert journal['original'] == original['defaults']
        report['steps'].append(dict(action='apply_saved_game', original_snapshot_retained=True))
        assert js("document.querySelector('[data-scene-operation=restore]').click();true")
        spin(lambda: window.device_scenes.job is not None or not (test_root / 'audio-scene-backup.json').exists())
        settle()
        restored = controller.inventory()['defaults']
        assert restored == original['defaults'], restored
        assert SceneAppPreferences(test_root).snapshot() == before
        assert not (test_root / 'audio-scene-backup.json').exists()
        assert not view.page().errors, view.page().errors
        # Wait for the asynchronous renderer to paint the final idle state.
        spin(lambda: js("document.querySelector('#audio-scenes-status').textContent.includes('原声音设置已恢复') && !document.querySelector('[data-scene-operation=refresh]').disabled"))
        js("window.__scenePaint=false;setTimeout(()=>window.__scenePaint=true,250);true")
        spin(lambda: js('window.__scenePaint === true'))
        report.update(passed=True, restored=restored, software_preferences_restored=True,
                      web_errors=view.page().errors, profiles=json.loads((test_root / 'audio-scenes.json').read_text(encoding='utf-8')))
        # Scroll to the scene cards and save the actual rendered settings view.
        js("document.querySelector('#viewport').scrollTop=0;true")
        app.processEvents()
        view.grab().save(str(output / 'settings-scenes.png'))
    except Exception as error:
        report.update(passed=False, error=repr(error), state=window.device_scenes.state)
        raise
    finally:
        settle()
        if (test_root / 'audio-scene-backup.json').exists():
            preferences = SceneAppPreferences(test_root)
            current_files = preferences.files()
            report['finally_restore'] = controller.restore(apply_app=preferences.restore,
                rollback_app=lambda: preferences.rollback(current_files))
        report['final_defaults'] = controller.inventory()['defaults']
        report['original_defaults_restored'] = report['final_defaults'] == original['defaults']
        if hasattr(window, 'web_studio'):
            view.grab().save(str(output / 'settings-scenes-latest.png'))
        atomic_json(output / 'roundtrip.json', report)
        WindowsAudio.set_default = original_set_default
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
    print(json.dumps({key: report[key] for key in ('passed', 'original_defaults_restored', 'software_preferences_restored')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
