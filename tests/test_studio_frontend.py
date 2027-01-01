"""Regression tests through the actual offline Qt/WebChannel presentation."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from PySide6.QtCore import QCoreApplication, QEvent, Slot
from PySide6.QtWidgets import QApplication
from voice_studio.web_studio import StudioBridge, install_web_studio
from voice_studio.ui import MainWindow


class RecordingBridge(StudioBridge):
    @Slot(str)
    def dispatch(self, raw):
        self.actions.append(json.loads(raw))


class FrontendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='voxmod-frontend-')
        cls.old_root = os.environ.get('VOICE_STUDIO_USER_DATA')
        os.environ['VOICE_STUDIO_USER_DATA'] = cls.temp.name
        cls.app = QApplication.instance() or QApplication([])
        cls.window = MainWindow(auto_probe=False)
        cls.window.natural_mode.choose('library')
        # Exercise reordering and search with a multi-model local library.
        # The public download only installs two models.
        from dataclasses import replace
        cls.window.models = [replace(model, weights=__file__) for model in cls.window.models]
        cls.view = install_web_studio(cls.window, bridge_type=RecordingBridge)
        cls.window.web_bridge.actions = []
        cls.window.resize(1380, 900)
        cls.window.show()
        cls.spin(lambda: cls.window.web_bridge.ready, 12)
        cls.window.web_bridge.timer.stop()

    @classmethod
    def tearDownClass(cls):
        cls.window.hide()
        cls.window.hotkeys.close() if hasattr(cls.window.hotkeys, 'close') else None
        cls.window.deleteLater()
        # This harness never enters app.exec(); processEvents alone does not
        # deliver DeferredDelete. Dispose the view/page before their profile and
        # before QApplication's Python shutdown destroys Chromium's context.
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        cls.app.processEvents()
        if cls.old_root is None:
            os.environ.pop('VOICE_STUDIO_USER_DATA', None)
        else:
            os.environ['VOICE_STUDIO_USER_DATA'] = cls.old_root
        cls.temp.cleanup()

    @classmethod
    def spin(cls, predicate, seconds=5):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            cls.app.processEvents()
            time.sleep(.005)
        if not predicate():
            raise AssertionError('Qt operation timed out')

    @classmethod
    def js(cls, script):
        result = []
        cls.view.page().runJavaScript(script, lambda value: result.append(value))
        cls.spin(lambda: bool(result))
        return result[0]

    def setUp(self):
        self.window.web_bridge.actions.clear()
        self.state = self.window.web_bridge.snapshot()
        self.state['page'] = 'library'
        self.send(self.state)
        self.js("(()=>{const q=document.querySelector('input[type=search]');q.value='';q.dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('[data-filter=all]')?.click();return true})()")

    def send(self, state):
        self.js('window.sonaferryReceive(' + json.dumps(json.dumps(state)) + ');true')

    def test_speaker_activity_is_visible_on_both_cards_only_while_running(self):
        self.state['page'] = 'work'
        self.state['run']['running'] = True
        self.state['speaker_focus'].update(visible=True, enabled=True, registered=True, locked=True)
        for status, expected in [('quiet','等待说话'),('muted','本段已过滤'),('passed','语音通过')]:
            self.state['speaker_focus']['activity'] = status
            self.send(self.state)
            values = self.js("JSON.stringify([...document.querySelectorAll('[data-focus-state]')].map(el=>el.textContent))")
            self.assertEqual(json.loads(values), [expected, expected])
        self.state['run']['running'] = False
        self.send(self.state)
        self.assertEqual(self.js("document.querySelector('[data-focus-state]').textContent"), '已开启')

    def test_reenroll_can_stop_the_live_engine_after_monitor_is_off(self):
        self.state['page'] = 'work'
        self.state['run']['running'] = True
        focus = self.state['speaker_focus']
        focus.update(visible=True, enabled=True, registered=True, locked=True,
                     can_enroll=False, can_stop_enroll=True, device='Mic')
        self.send(self.state)
        button = "document.querySelector('#focus-dialog [data-focus-op=enroll]')"
        self.js("document.querySelector('[data-focus-op=open]').click()")
        try:
            self.assertFalse(self.js(button+'.disabled'))
            self.assertIn('停止变声并重新录入', self.js(button+'.textContent'))
            self.js(button+'.click()')
            self.spin(lambda: {'action':'speaker_focus','value':'stop_enroll'} in self.window.web_bridge.actions)
            focus.update(busy=True, phase='releasing', can_stop_enroll=False)
            self.send(self.state)
            self.assertIn('释放', self.js("document.querySelector('#focus-cue').textContent"))
            self.state['run']['running'] = False
            focus.update(busy=False, phase='error', message='请重试', can_enroll=True, locked=False)
            self.send(self.state)
            self.assertFalse(self.js(button+'.disabled'))
            self.assertIn('重试', self.js(button+'.textContent'))
            self.js(button+'.click()')
            self.spin(lambda: {'action':'speaker_focus','value':'enroll'} in self.window.web_bridge.actions)
        finally:
            self.js("document.querySelector('#focus-dialog').close()")

    def test_live_filter_switch_on_both_cards_and_clear_tradeoff(self):
        self.state['page'] = 'work'
        self.state['run']['running'] = True
        focus = self.state['speaker_focus']
        focus.update(visible=True, enabled=True, registered=True, locked=True, activity='reduced',
                     mode='continuous', can_change_mode=True)
        self.send(self.state)
        self.assertEqual(self.js("document.querySelectorAll('[data-focus-mode=continuous][aria-pressed=true]').length"), 2)
        self.assertIn('旁音', self.js("document.querySelector('[data-focus-caption]').textContent"))
        self.assertIn('压低', self.js("document.querySelector('[data-focus-state]').textContent"))
        self.js("document.querySelector('[data-focus-mode=strict]').click()")
        self.spin(lambda: {'action':'speaker_focus','value':'strict'} in self.window.web_bridge.actions)
        focus.update(mode='strict')
        self.send(self.state)
        self.assertEqual(self.js("document.querySelectorAll('[data-focus-mode=strict][aria-pressed=true]').length"), 2)

    def test_dialect_is_separate_from_mandarin_on_both_cards(self):
        self.state['page']='work'
        focus=self.state['speaker_focus']
        focus.update(visible=True,enabled=True,registered=True,readings=['standard'],reason='',
                     can_enroll=True,can_stop_enroll=False,locked=False,device='Mic')
        self.send(self.state)
        self.assertEqual(self.js("document.querySelectorAll('[data-focus-op=dialect]').length"),2)
        self.js("document.querySelector('[data-focus-op=dialect]').click()")
        try:
            self.assertIn('方言',self.js("document.querySelector('#focus-title').textContent"))
            self.assertIn('方言',self.js("document.querySelector('#focus-guidance').textContent"))
            self.assertTrue(self.js("document.querySelector('[data-focus-op=forget]').hidden"))
            self.js("document.querySelector('#focus-dialog [data-focus-op=enroll]').click()")
            self.spin(lambda: {'action':'speaker_focus','value':'enroll_dialect'} in self.window.web_bridge.actions)
            focus.update(readings=['standard','dialect'],slot='dialect',phase='success')
            self.send(self.state)
            self.assertIn('自动',self.js("document.querySelector('#focus-message').textContent"))
        finally:
            self.js("document.querySelector('#focus-dialog').close()")
        self.js("document.querySelector('[data-focus-op=dialect]').click()")
        self.js("document.querySelector('[data-focus-op=forget]').click()")
        self.assertIn('方言',self.js("document.querySelector('#focus-delete').textContent"))
        # Chromium can queue the old close event past a rapid reopen.
        self.js("document.querySelector('#focus-dialog').dispatchEvent(new Event('close'))")
        self.js("document.querySelector('[data-focus-op=delete]').click()")
        self.spin(lambda:{'action':'speaker_focus','value':'delete_dialect'} in self.window.web_bridge.actions)
        focus.update(readings=['standard'],phase='idle')
        self.send(self.state)
        self.assertFalse(self.js("document.querySelector('#focus-dialog').open"))

    def test_original_alias_is_searchable(self):
        ids = json.loads(self.js("JSON.stringify((()=>{const q=document.querySelector('input[type=search]');q.value='男生5';q.dispatchEvent(new Event('input',{bubbles:true}));return [...document.querySelectorAll('[data-model-id]')].filter(e=>e.matches('article')).map(e=>e.dataset.modelId)})())"))
        self.assertEqual(ids, ['free_male'])

    def test_natural_mode_focuses_on_one_voice_and_preserves_explicit_library_switch(self):
        self.state['page'] = 'work'
        self.state['voice_engine'].update(selected='natural', available=True,
            reference_id='rvc_1e06a35d8669464f72e4')
        self.send(self.state)
        self.assertEqual('自然女声', self.js("document.querySelector('#hero-name').textContent"))
        self.assertTrue(self.js("[...document.querySelectorAll('[data-library-only]')].every(e=>e.hidden)"))
        self.assertTrue(self.js("document.querySelector('[data-engine=natural]').getAttribute('aria-pressed')==='true'"))
        self.js("document.querySelector('[data-engine=library]').click();true")
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual({'action': 'voice_engine', 'value': 'library'}, self.window.web_bridge.actions[-1])

    def test_recording_entry_is_replaced_with_explicit_processed_ear_return(self):
        self.state['page'] = 'work'
        self.state['ear_return'].update(active=False, pending=False, enabled=True, text='开启耳返')
        self.send(self.state)
        self.assertFalse(self.js("!!document.querySelector('[data-action=record]')"))
        self.assertEqual('开启耳返', self.js("document.querySelector('[data-action=ear_return]').textContent"))
        self.js("document.querySelector('[data-action=ear_return]').click();true")
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual({'action': 'ear_return'}, self.window.web_bridge.actions[-1])

    def test_missing_devices_are_labelled_and_monitor_route_is_clear(self):
        self.state['page'] = 'work'
        for key in ('mic', 'monitor', 'output'):
            self.state['combos'][key].update(index=-1,options=[])
        self.send(self.state)
        self.assertIn('麦克风',self.js("document.querySelector('.route-select').selectedOptions[0]?.text || ''"))
        self.assertIn('耳机',self.js("document.querySelector('[data-combo=monitor]').selectedOptions[0]?.text || ''"))
        self.state['ear_return']['monitor_only'] = True
        self.send(self.state)
        self.assertIn('仅本机耳返',self.js("document.querySelector('#route-output').textContent"))
        self.assertIn('未发送',self.js("document.querySelector('#route-receiver').textContent"))
        self.state['ear_return']['monitor_only'] = False
        self.state['combos']['mic'].update(index=0,options=[dict(label='USB MIC',enabled=True)])
        self.send(self.state)
        self.assertEqual('USB MIC',self.js("document.querySelector('.route-select').selectedOptions[0].text"))

    def test_latency_buttons_show_real_block_compute_cost_and_underruns(self):
        self.state['page'] = 'work'
        self.state['combos']['profile']['enabled'] = True
        self.send(self.state)
        self.assertEqual(6,self.js('document.querySelectorAll("[data-latency]").length'))
        self.js("document.querySelectorAll('[data-latency]')[1].click()")
        self.spin(lambda:dict(action='combo',key='profile',value=1) in self.window.web_bridge.actions)
        self.state['run'].update(running=True,active=True,phase='running')
        self.state['quality'].update(block_ms=160,infer_ms=94.8,underruns=3,dropped=0,monitor_underruns=2)
        self.send(self.state)
        self.assertTrue(self.js("[...document.querySelectorAll('[data-latency]')].every(e=>e.disabled)"))
        self.assertEqual('160 ms',self.js("document.querySelector('#actual-block').textContent"))
        self.assertIn('94.8',self.js("document.querySelector('#actual-compute').textContent"))
        self.assertIn('3',self.js("document.querySelector('#actual-gaps').textContent"))

    def test_import_dialog_preserves_edits_requires_authorization_and_uses_native_picker(self):
        self.state['personal'].update(available=True,phase='idle',engine_ready=False,reference='')
        self.send(self.state)
        self.assertTrue(self.js("(()=>{let b=document.querySelector('[data-page=library] [data-import]');if(!b)return false;b.click();return true})()"))
        try:
            self.assertTrue(self.js("document.querySelector('#import-dialog').open"))
            self.js("document.querySelector('[data-pick=reference]').click()")
            self.spin(lambda:dict(action='personal',operation='pick',key='reference') in self.window.web_bridge.actions)
            self.state['personal']['reference']='sample.wav'
            self.send(self.state)
            self.assertTrue(self.js("document.querySelector('#save-import').disabled"))
            self.js("(()=>{const n=document.querySelector('#voice-name');n.value='本地音色'; n.dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('#voice-consent').click()})()")
            self.send(self.state)
            self.assertEqual('本地音色',self.js("document.querySelector('#voice-name').value"))
            self.js("document.querySelector('#save-import').click()")
            self.spin(lambda:any(a.get('operation')=='import' for a in self.window.web_bridge.actions))
            request=next(a for a in self.window.web_bridge.actions if a.get('operation')=='import')
            self.assertEqual(request,dict(action='personal',operation='import',name='本地音色',kind='reference',gender='neutral',consent=True))
            self.state['personal'].update(phase='error',message='录音太短')
            self.send(self.state)
            self.assertTrue(self.js("document.querySelector('#import-dialog').open"))
            self.assertIn('录音太短',self.js("document.querySelector('#import-feedback').textContent"))
        finally:
            self.js("document.querySelector('#import-dialog')?.close()")

    def test_personal_reference_hero_never_uses_the_legacy_female_label(self):
        self.state['page']='work'
        voice=self.state['voices'][0]
        voice.update(name='新男声',kind='reference',personal=True,gender='male')
        self.state['voice_engine'].update(selected='natural',personal=True,
                   reference='新男声',reference_id=voice['id'],available=False)
        self.send(self.state)
        self.assertEqual('新男声',self.js("document.querySelector('#hero-name').textContent"))
        self.assertTrue(self.js("document.querySelector('#reference-setup').getClientRects().length>0"))
        self.assertFalse(self.js("!!document.querySelector('#latency-buttons').getClientRects().length"))

    def test_voice_direction_buttons_dispatch_explicit_choices_and_disable_when_busy(self):
        self.state['page'] = 'work'
        self.send(self.state)
        clicked = self.js("(()=>{const b=document.querySelector('[data-voice-direction=male_to_female]');if(!b)return false;b.click();return true})()")
        self.assertTrue(clicked)
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1],
                         {'action': 'voice_direction', 'value': 'male_to_female'})
        self.state['run']['active'] = True
        self.send(self.state)
        self.assertTrue(self.js("[...document.querySelectorAll('[data-voice-direction]')].every(b=>b.disabled)"))

    def test_workstation_quality_has_an_explicit_action_that_disables_while_running(self):
        self.state['page'] = 'settings'
        self.state['combos']['component']['enabled'] = True
        self.state['components'] = [dict(id='cpu', name='CPU', available=True)]
        self.send(self.state)
        self.assertTrue(self.js("document.querySelector('[data-action=workstation_quality]').disabled"))
        self.js("document.querySelector('[data-action=lightweight_quality]').click()")
        self.spin(lambda: {'action':'lightweight_quality'} in self.window.web_bridge.actions)
        self.window.web_bridge.actions.clear()
        self.state['components'].append(dict(id='cuda13', name='CUDA 13', available=True))
        self.send(self.state)
        self.assertFalse(self.js("document.querySelector('[data-action=workstation_quality]').disabled"))
        self.assertTrue(self.js("(()=>{const b=document.querySelector('[data-action=workstation_quality]');if(!b)return false;b.click();return true})()"))
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1], {'action': 'workstation_quality'})
        self.state['run']['active'] = True
        self.send(self.state)
        self.assertTrue(self.js("document.querySelector('[data-action=workstation_quality]').disabled"))
        self.assertTrue(self.js("document.querySelector('[data-action=lightweight_quality]').disabled"))

    def test_device_scene_uses_endpoint_ids_and_exposes_restore(self):
        self.state['page'] = 'settings'
        self.state['audio_scenes'] = {
            'loaded': True, 'busy': False, 'message': '', 'can_restore': True,
            'inputs': [{'id': 'capture-headset', 'name': 'Headset microphone'}],
            'outputs': [{'id': 'render-headset', 'name': 'Headset audio'},
                        {'id': 'render-display', 'name': 'Display speakers'}],
            'scenes': [{'id': 'game', 'saved': True, 'available': True,
                        'input_endpoint_id': 'capture-headset', 'playback_endpoint_id': 'render-headset'},
                       {'id': 'daily', 'saved': False, 'available': False}]}
        self.send(self.state)
        self.assertTrue(self.js("(()=>{const b=document.querySelector('[data-scene-save=game]');if(!b)return false;b.click();return true})()"))
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1],
                         {'action': 'audio_scene', 'operation': 'save_apply', 'scene': 'game',
                          'input_endpoint_id': 'capture-headset', 'playback_endpoint_id': 'render-headset'})
        self.js("(()=>{const s=document.querySelector('[data-scene-id=game][data-scene-field=playback_endpoint_id]');s.value='render-display';s.dispatchEvent(new Event('change',{bubbles:true}));document.querySelector('[data-scene-save=game]').click();return true})()")
        self.state['audio_scenes']['busy'] = True
        self.send(self.state)
        self.state['audio_scenes']['busy'] = False
        self.state['audio_scenes']['message'] = '声音设置未完成：设备已断开'
        self.send(self.state)
        self.assertEqual(self.js("document.querySelector('[data-scene-id=game][data-scene-field=playback_endpoint_id]').value"), 'render-display')
        self.window.web_bridge.actions.clear()
        self.js("document.querySelector('[data-scene-operation=restore]').click();true")
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1], {'action': 'audio_scene', 'operation': 'restore'})
        self.state['run']['active'] = True
        self.send(self.state)
        self.assertTrue(self.js("[...document.querySelectorAll('[data-scene-save],[data-scene-apply],[data-scene-operation=restore]')].every(b=>b.disabled)"))

    def test_search_casefolds_private_notes(self):
        self.state['voices'][0]['note'] = 'Stream MIX'
        self.send(self.state)
        ids = json.loads(self.js("JSON.stringify((()=>{const q=document.querySelector('input[type=search]');q.value='stream mix';q.dispatchEvent(new Event('input',{bubbles:true}));return [...document.querySelectorAll('article[data-model-id]')].map(e=>e.dataset.modelId)})())"))
        self.assertEqual(ids, [self.state['voices'][0]['id']])

    def test_reorder_keeps_use_bound_to_visible_voice(self):
        target = self.state['voices'][2]['id']
        self.state['voices'][2], self.state['voices'][3] = self.state['voices'][3], self.state['voices'][2]
        self.send(self.state)
        self.window.web_bridge.actions.clear()
        self.js('(()=>{const c=document.querySelector(\'article[data-model-id="' + target + '"]\');c.querySelector(\'[data-action="use"],[data-tone]\').click();return true})()')
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1].get('id'), target)

    def test_renamed_voice_updates_visible_card(self):
        target = self.state['voices'][2]['id']
        self.state['voices'][2]['name'] = 'New display name'
        self.send(self.state)
        name = self.js('document.querySelector(\'article[data-model-id="' + target + '"] h3\').textContent')
        self.assertEqual(name, 'New display name')

    def test_active_preview_has_inline_stop(self):
        target = self.state['voices'][0]['id']
        self.state['preview'] = True
        self.state['preview_state'] = {'id': target, 'phase': 'playing', 'position': 1, 'duration': 10, 'error': ''}
        self.send(self.state)
        count = self.js("[...document.querySelectorAll('[data-action=stop_preview]')].filter(e=>e.getClientRects().length).length")
        self.assertGreaterEqual(count, 1)

    def test_missing_preview_is_not_an_enabled_action(self):
        self.state['voices'][0]['preview_available'] = False
        self.send(self.state)
        disabled = self.js('document.querySelector(\'article[data-model-id="' + self.state['voices'][0]['id'] + '"] [data-action=preview]\').disabled')
        self.assertTrue(disabled)

    def test_export_label_dispatches_export(self):
        self.state['page'] = 'account'
        self.send(self.state)
        self.window.web_bridge.actions.clear()
        found = self.js("(()=>{const b=[...document.querySelectorAll('button')].find(e=>e.getClientRects().length&&e.textContent.includes('导出诊断'));if(b)b.click();return !!b})()")
        self.assertTrue(found, 'About exposes diagnostic export')
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1]['action'], 'export')

    def test_first_saved_preset_can_be_applied(self):
        self.state['page'] = 'settings'
        self.state['combos']['preset'] = {'index': 0, 'enabled': True,
                                          'options': [{'label': 'My first voice', 'enabled': True}]}
        self.send(self.state)
        self.assertFalse(self.js("document.querySelector('[data-action=apply_preset]').disabled"))

    def test_telemetry_does_not_steal_readiness_button_focus(self):
        self.state['page'] = 'work'
        self.send(self.state)
        focused = self.js("(()=>{const b=document.querySelector('#readiness-list button');b?.focus();return !!b&&document.activeElement===b})()")
        self.assertTrue(focused)
        self.state['level'] = 45
        self.send(self.state)
        self.assertTrue(self.js("document.querySelector('#readiness-list').contains(document.activeElement)"))

    def test_favorite_after_reorder_keeps_visible_voice_id(self):
        target = self.state['voices'][2]['id']
        self.state['voices'][2], self.state['voices'][4] = self.state['voices'][4], self.state['voices'][2]
        self.send(self.state)
        self.window.web_bridge.actions.clear()
        self.js('document.querySelector(\'article[data-model-id="' + target + '"] [data-action=favorite]\').click();true')
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1]['id'], target)

    def test_note_save_waits_for_confirmed_snapshot(self):
        target = self.state['voices'][0]['id']
        self.js('document.querySelector(\'article[data-model-id="' + target + '"] [data-action=note]\').click();true')
        self.assertTrue(self.js("document.querySelector('#note-dialog').open"))
        self.js("document.querySelector('#voice-note').value='My test note';document.querySelector('#save-note').click();true")
        self.spin(lambda: any(a.get('action') == 'note' for a in self.window.web_bridge.actions))
        self.assertTrue(self.js("document.querySelector('#note-dialog').open"), 'A pending write does not claim success')
        self.state['voices'][0]['note'] = 'My test note'
        self.send(self.state)
        self.assertFalse(self.js("document.querySelector('#note-dialog').open"))

    def test_visible_start_does_not_dispatch_duplicate_requests(self):
        self.state['page'] = 'work'
        self.state['run'].update(enabled=True, active=False, phase='idle')
        self.send(self.state)
        self.window.web_bridge.actions.clear()
        self.js("(()=>{const b=document.querySelector('[data-action=run]');b.click();b.click();return true})()")
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(sum(a.get('action') == 'run' for a in self.window.web_bridge.actions), 1)

    def test_cards_explain_sound_without_raw_measurement_jargon(self):
        self.state['voices'][0]['info'] = {
            **self.state['voices'][0].get('info', {}),
            'traits': ['估计基频 137.4 Hz', '频谱重心 1446.7 Hz'],
            'acoustic_analysis': {'median_f0_hz': 137.4},
        }
        self.send(self.state)
        labels = self.js('document.querySelector(\'article[data-model-id="' + self.state['voices'][0]['id'] + '"] .voice-tags\').textContent')
        self.assertNotIn('Hz', labels)
        self.assertNotIn('频谱', labels)

    def test_missing_public_models_have_a_local_folder_action(self):
        self.state['page'] = 'settings'
        self.state['readiness']['resources'] = {'ready': False, 'reason': '缺少 HuBERT / RMVPE',
                                                'missing': ['HuBERT', 'RMVPE'], 'required': True, 'pending': False}
        self.send(self.state)
        self.window.web_bridge.actions.clear()
        found = self.js("(()=>{const b=document.querySelector('[data-action=assets_location]');if(b&&b.getClientRects().length)b.click();return !!b&&b.getClientRects().length>0})()")
        self.assertTrue(found, 'Missing bases can be located from device settings')
        self.spin(lambda: bool(self.window.web_bridge.actions))
        self.assertEqual(self.window.web_bridge.actions[-1]['action'], 'assets_location')

    def test_model_operation_feedback_remains_visible(self):
        self.state['model_status'] = '正在扫描本地音色：12 / 65'
        self.send(self.state)
        visible = self.js("[...document.querySelectorAll('[role=status]')].some(e=>e.getClientRects().length&&e.textContent.includes('正在扫描本地音色'))")
        self.assertTrue(visible)

    def test_preview_failure_has_persistent_feedback_and_recovery(self):
        self.state['page'] = 'work'
        self.state['preview_state'] = {'id': None, 'phase': 'failed', 'position': 0, 'duration': 0,
                                       'error': '未找到可用耳机，请选择试听输出'}
        self.send(self.state)
        visible = self.js("[...document.querySelectorAll('[role=status]')].some(e=>e.getClientRects().length&&e.textContent.includes('未找到可用耳机'))")
        self.assertTrue(visible)


if __name__ == '__main__':
    unittest.main()
