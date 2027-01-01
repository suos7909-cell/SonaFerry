"""Native file selection and lifecycle of the private, one-shot importer."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog

from .domain import app_root, read_catalog, user_root
from .personal_voices import is_personal, check_label, remove_voice
from .xvc_mode import availability


class PersonalLibrary(QObject):
    dialogs = {
        'reference': ('选择单人说话录音', '录音 (*.wav *.mp3 *.flac *.ogg)'),
        'rvc': ('选择 RVC 推理模型', 'RVC 权重 (*.pth)'),
        'index': ('选择与模型配套的检索文件', 'RVC 特征索引 (*.index)'),
    }

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.files = {}
        self.phase = 'idle'
        self.message = ''
        self.revision = 0
        self.engine_ready = availability(engine_only=True)['ready']
        self.child = QProcess(self)
        self.child.finished.connect(self._finished)
        self.child.errorOccurred.connect(self._error)
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.timeout.connect(self._expired)
        self.timed_out = False

    @property
    def busy(self):
        return self.phase == 'importing'

    def available(self):
        w = self.window
        return not (self.busy or w.cloud or w.local or w.running or w.loading or w.stopping or w.probing
                    or w.route_checking or w.device_scenes.state['busy'] or w.resource_dialog
                    or getattr(getattr(w,'speaker_focus',None),'busy',False))

    def snapshot(self):
        return dict(phase=self.phase, message=self.message, available=self.available(),
                    engine_ready=self.engine_ready, revision=self.revision,
                    **{key:self.files[key].name if key in self.files else '' for key in self.dialogs})

    def refresh_engine(self):
        self.engine_ready = availability(engine_only=True)['ready']
        mode = self.window.natural_mode
        mode.available = mode.check_availability()
        self.window.update_actions()

    def dispatch(self, request):
        if not self.available():
            raise ValueError('请先停止变声并等待当前操作完成。')
        w = self.window
        action = request.get('operation')
        if action == 'pick':
            key = request.get('key')
            if not isinstance(key,str) or key not in self.dialogs:
                raise ValueError('文件类型无效。')
            title, pattern = self.dialogs[key]
            filename, _ = QFileDialog.getOpenFileName(w,title,'',pattern)
            if filename:
                self.files[key] = Path(filename)
                if key == 'rvc':
                    self.files.pop('index',None)
                self.phase, self.message = 'idle',''
        elif action == 'clear_index':
            self.files.pop('index',None)
        elif action == 'reset':
            self.files.clear()
            self.phase, self.message = 'idle',''
            self.refresh_engine()
        elif action == 'setup':
            installer = app_root()/'安装参考音色.bat'
            if request.get('confirm') is not True:
                raise ValueError('请确认下载独立的参考音色组件。')
            if not installer.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(installer))):
                raise ValueError('请在程序目录双击“安装参考音色.bat”。')
            self.message = '请在安装窗口查看进度。完成后点击重新检测。'
        elif action == 'refresh':
            self.refresh_engine()
            self.message = '参考音色组件已准备。' if self.engine_ready else '还未检测到完整的参考音色组件。'
        elif action == 'import':
            self._start(request)
        elif action == 'remove':
            if request.get('confirm') is not True:
                raise ValueError('请先确认移除本机音色副本。')
            self._remove(request.get('id'))
        else:
            raise ValueError('音色操作无效。')

    def _start(self, request):
        if not set(request).issubset({'action','operation','kind','name','gender','consent'}):
            raise ValueError('请通过文件选择器指定本机文件。')
        kind, gender = request.get('kind'),request.get('gender')
        if kind not in ('reference','rvc') or kind not in self.files:
            raise ValueError('请先选择要导入的文件。')
        if request.get('consent') is not True:
            raise ValueError('请先确认你有权使用这份录音或模型。')
        name = check_label(request.get('name'),gender)
        payload = dict(kind=kind, source=str(self.files[kind]),name=name,gender=gender,consent=True)
        if kind == 'rvc' and 'index' in self.files:
            payload['index'] = str(self.files['index'])
        root = app_root()
        self.window.stop_preview()
        self.window.parameter_timer.stop()
        self.window.commit_parameters()
        self.phase, self.message = 'importing','正在本机校验音色…'
        self.timed_out = False
        env = QProcessEnvironment.systemEnvironment()
        env.insert('VOICE_STUDIO_USER_DATA', str(user_root().resolve()))
        self.child.setProcessEnvironment(env)
        self.child.setWorkingDirectory(str(root))
        self.child.setStandardErrorFile(QProcess.nullDevice())
        self.timeout.start(180000)
        self.child.start(sys.executable, ['-I','-B','-X','utf8','-u',str(root/'scripts/import_voice.py')])
        self.child.write(json.dumps(payload).encode('utf-8'))
        self.child.closeWriteChannel()
        self.window.update_actions()

    def _expired(self):
        self.timed_out = True
        self.child.kill()

    def _error(self,error):
        if error == QProcess.FailedToStart:
            self.timeout.stop()
            self.phase, self.message = 'error','导入进程无法启动，请检查程序目录。'
            self.window.update_actions()

    def _finished(self, code, status):
        self.timeout.stop()
        self.phase = 'error'
        raw = bytes(self.child.readAllStandardOutput())
        try:
            if self.timed_out:
                raise ValueError('校验超时，请关闭高负载程序再试。')
            if status != QProcess.NormalExit or not raw or len(raw) > 4096:
                raise ValueError('导入未完成，请检查文件和可用内存。')
            result = json.loads(raw)
            if code or not is_personal(result.get('id')):
                raise ValueError(result.get('error') or '音色导入未完成。')
            w = self.window
            w.models = read_catalog()
            model = next((v for v in w.models if v.id == result['id']),None)
            if not model:
                raise ValueError('音色未能加入本机音色库。')
            w.render_library()
            w.select_model(model)
            self.files.clear()
            self.phase = 'done'
            self.revision += 1
            self.message = f'已添加并选用「{model.name}」'
            if model.version == 'xvc' and not w.natural_mode.available['ready']:
                self.message += '。请先安装 X-VC 参考音色组件。'
        except (OSError,ValueError,TypeError,AttributeError) as exc:
            self.message = str(exc)[:240]
        self.window.update_actions()

    def _remove(self,identifier):
        w = self.window
        if not is_personal(identifier) or not any(m.id == identifier for m in w.models):
            raise ValueError('仅可移除当前音色库中的本机导入副本。')
        w.stop_preview()
        remove_voice(identifier)
        w.models = read_catalog()
        if w.selected.id == identifier:
            replacement = next((m for m in w.models if m.installed and m.version != 'xvc'), None)
            if replacement is None:
                replacement = next((m for m in w.models if m.installed),w.models[0])
            if replacement.installed:
                w.select_model(replacement)
            else:
                w.selected = replacement
                w.settings.model_id = replacement.id
                w.settings.index_rate = 0
                w.index_rate.set_value(0)
                w.natural_mode.choose('library')
                w.store.save(w.settings)
                w.refresh_selected()
        w.library_preferences.update(identifier,favorite=False,note='')
        self.revision += 1
        self.phase,self.message = 'removed','已移除本机副本，原文件仍保留。'
        w.render_library()
        w.update_actions()
