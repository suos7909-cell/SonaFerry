"""Asynchronous presentation adapter for journaled Windows device scenes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from PySide6.QtCore import QObject

from .domain import atomic_json


class SceneAppPreferences:
    FIELDS = ('hostapi', 'input_key', 'monitor_key')

    def __init__(self, root):
        self.root = Path(root)

    def _raw(self):
        try:
            data = json.loads((self.root / 'settings.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError('已有声音设置无法读取，原文件已保留。')
        return data

    def snapshot(self):
        raw = self._raw()
        from .domain import AudioSettings
        defaults = AudioSettings()
        preview = self.root / 'preview-output.json'
        data = json.loads(preview.read_text(encoding='utf-8')) if preview.exists() else {}
        return {**{key: raw.get(key, getattr(defaults, key)) for key in self.FIELDS},
                'preview_output_id': data.get('endpoint_id', ''),
                'preview_output_present': preview.exists()}

    def files(self):
        return {name: (self.root / name).read_bytes() if (self.root / name).exists() else None
                for name in ('settings.json', 'preview-output.json')}

    def rollback(self, files):
        errors = []
        for name, contents in files.items():
            path = self.root / name
            try:
                if contents is None:
                    path.unlink(missing_ok=True)
                else:
                    staged = path.with_name(path.name + '.scene-recovery-' + uuid.uuid4().hex)
                    staged.write_bytes(contents)
                    os.replace(staged, path)
            except OSError as error:
                errors.append(str(error))
        if errors:
            raise OSError('软件声音偏好恢复未完成：' + '; '.join(errors))

    def _write(self, fields, preview_id, preview_present):
        prior = self.files()
        raw = self._raw()
        raw.update({key: fields[key] for key in self.FIELDS if key in fields})
        try:
            atomic_json(self.root / 'settings.json', raw)
            if preview_present:
                atomic_json(self.root / 'preview-output.json', {'schema': 1, 'endpoint_id': preview_id})
            else:
                (self.root / 'preview-output.json').unlink(missing_ok=True)
        except Exception:
            self.rollback(prior)
            raise

    def apply_scene(self, scene):
        from .runtime import device_key
        from .preview_audio import endpoint_identity
        input_key = device_key({'hostapi_name': 'Windows WASAPI',
                                'identity_status': 'resolved', 'endpoint_flow': 1,
                                'endpoint_id': scene['input_endpoint_id']})
        # Monitoring must be explicitly re-enabled after switching to speakers.
        self._write({'hostapi': 'Windows WASAPI', 'input_key': input_key, 'monitor_key': ''},
                    endpoint_identity(scene['playback_endpoint_id']), True)

    def restore(self, saved):
        self._write(saved, saved.get('preview_output_id', ''), saved.get('preview_output_present', False))


class DeviceScenesPresenter(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.job = None
        self.revision = 0
        self.state = dict(loaded=False, busy=False, inputs=[], outputs=[], scenes=[],
                          can_restore=False, legacy_restore=False, message='')

    def snapshot(self):
        result = dict(self.state)
        # Make recovery visible immediately after a restart, before enumeration.
        root = self.window.store.root
        result['legacy_restore'] = (root / 'audio-route-backup.json').exists()
        result['can_restore'] = (root / 'audio-scene-backup.json').exists()
        return result

    def _idle(self):
        w = self.window
        return not (self.job or w.running or w.loading or w.stopping or w.probing
                    or getattr(getattr(w, 'speaker_focus', None), 'busy', False)
                    or w.route_checking or w.resource_dialog is not None)

    def dispatch(self, request):
        operation = request.get('operation')
        if operation not in ('refresh', 'save_apply', 'apply', 'restore', 'restore_route'):
            raise ValueError('设备场景操作无效。')
        if not self._idle():
            raise ValueError('请先停止变声，等待当前设备操作结束。')
        if operation == 'restore_route':
            self.window.show_audio_setup()
            return
        scene_id = request.get('scene')
        if operation in ('save_apply', 'apply') and scene_id not in ('game', 'daily'):
            raise ValueError('设备场景无效。')
        w = self.window
        root = w.store.root
        preferences = SceneAppPreferences(root)
        if w.parameter_timer.isActive():
            from dataclasses import asdict
            w.parameter_timer.stop()
            raw = preferences._raw()
            raw.update(asdict(w.collect_settings()))
            atomic_json(root / 'settings.json', raw)
        # Capture immutable preferences on the GUI thread. No Qt objects cross
        # into the Windows COM worker and no device writes block the renderer.
        saved_preferences = preferences.snapshot() if operation != 'refresh' else {}
        original_files = preferences.files()
        w.stop_preview()

        def run():
            import comtypes
            from .audio_scenes import AudioSceneController
            comtypes.CoInitialize()
            try:
                controller = AudioSceneController(root=root)
                result = {}
                error = ''
                try:
                    if operation == 'save_apply':
                        controller.save_scene(scene_id, request.get('input_endpoint_id'), request.get('playback_endpoint_id'))
                    if operation in ('save_apply', 'apply'):
                        result = controller.apply_scene(scene_id, app_settings=saved_preferences,
                            apply_app=preferences.apply_scene,
                            rollback_app=lambda: preferences.rollback(original_files))
                    elif operation == 'restore':
                        result = controller.restore(apply_app=preferences.restore,
                            rollback_app=lambda: preferences.rollback(original_files))
                except Exception as failure:
                    error = str(failure)
                inventory = controller.inventory()
                return {'summary': controller.summary(inventory=inventory), 'result': result,
                        'operation': operation, 'error': error}
            finally:
                comtypes.CoUninitialize()

        from .account_ui import AccountJob
        job = AccountJob(run, self)
        self.job = job
        self.state.update(busy=True, message='正在检测声音设备…' if operation == 'refresh' else '正在应用声音设置，请稍候…')
        w.update_actions()
        job.result.connect(self._completed)
        job.error.connect(self._failed)
        def finished():
            self.job = None
            self.state['busy'] = False
            if operation != 'refresh':
                try:
                    self._sync_widgets()
                except (OSError, ValueError) as error:
                    self._failed(str(error))
            w.update_actions()
            job.deleteLater()
        job.finished.connect(finished)
        job.start()

    def _completed(self, payload):
        from .routing import endpoint_kind
        summary = payload['summary']
        endpoints = summary.get('endpoints', [])
        def physical(flow):
            return [{'id': row['id'], 'name': row.get('name', row['id'])} for row in endpoints
                    if row.get('flow') == flow and row.get('state', row.get('endpoint_state')) == 1
                    and endpoint_kind(row) == 'physical']
        scenes = summary.get('scenes', {})
        rows = [dict(row, id=key) for key, row in scenes.items()] if isinstance(scenes, dict) else scenes
        self.state.update(loaded=True, inputs=physical(1), outputs=physical(0), scenes=rows,
            can_restore=summary.get('restore_available', False),
            active_scene=summary.get('active_scene'), legacy_restore=summary.get('legacy_restore_available', False))
        operation = payload['operation']
        if payload.get('error'):
            message = '声音设置未完成：' + payload['error']
            self.window.add_log(message)
        elif operation == 'restore':
            preserved = payload['result'].get('preserved', [])
            pending = payload['result'].get('pending', [])
            message = ('部分声音设置待恢复，记录已保留：' + '; '.join(row['reason'] for row in pending)
                       if pending else '原声音设置已恢复。')
            if preserved:
                message += '你后来在 Windows 更改的设备选择已保留。'
        elif operation in ('apply', 'save_apply'):
            message = '设备场景已应用。原声音设置已保留，可一键恢复。'
            self.revision += 1
            self.state['last_applied'] = dict(revision=self.revision, scene=payload['result']['scene_id'])
        else:
            message = '设备已更新。' if endpoints else '没有检测到可用的实体声音设备，请连接后重试。'
        self.state['message'] = summary.get('recovery_error') or summary.get('legacy_message') or message

    def _sync_widgets(self):
        w = self.window
        loaded = w.store.load()
        for key in SceneAppPreferences.FIELDS:
            setattr(w.settings, key, getattr(loaded, key))
        blocked = w.hostapi.blockSignals(True)
        if w.hostapi.findText(w.settings.hostapi) < 0:
            w.hostapi.addItem(w.settings.hostapi)
        w.hostapi.setCurrentText(w.settings.hostapi)
        w.hostapi.blockSignals(blocked)
        w.populate_devices(persist=False)
        w.refresh_preview_outputs()
        identity = SceneAppPreferences(w.store.root).snapshot()['preview_output_id']
        blocked = w.preview_output.blockSignals(True)
        w.preview_output.setCurrentIndex(max(0, w.preview_output.findData(identity)))
        w.preview_output.blockSignals(blocked)

    def _failed(self, message):
        self.state['message'] = '声音设置未完成：' + message
        self.window.add_log(self.state['message'])
