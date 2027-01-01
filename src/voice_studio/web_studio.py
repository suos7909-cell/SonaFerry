"""Offline presentation of the approved design; the existing Qt controller owns audio.

The renderer receives display data, never model paths, tokens or credentials.
Only named, validated actions can cross the local WebChannel boundary.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import sys

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QDesktopServices, QPainterPath, QRegion
from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView

from .domain import app_root, user_root
from .branding import PRODUCT_NAME
from .product_info import installed_version

PAGES = ('work', 'library', 'account', 'settings')
SLIDERS = {'pitch': 'pitch', 'formant': 'formant', 'rms': 'rms_mix',
           'gain': 'output_gain', 'noise': 'denoise_strength', 'index_rate': 'index_rate'}
COMBOS = {'scheme': 'route_mode', 'mic': 'mic', 'output': 'output', 'monitor': 'monitor',
          'local_output': 'output',
          'hostapi': 'hostapi', 'component': 'component_choice', 'device': 'device_choice',
          'clarity': 'content_context', 'pitch_mode': 'pitch_protection',
          'profile': 'profile', 'preset': 'preset_choice', 'hum_filter': 'hum_filter'}
CHECKS = {'input_noise': 'input_noise', 'output_noise': 'output_noise', 'tail': 'tail_protection',
          'gpu_diagnostics': 'gpu_activity_diagnostics'}
WINDOWS_STUDIO_SURFACE = sys.platform == 'win32'
STUDIO_SURFACE_COLORS = {'light': '#F4F5F7', 'dark': '#101115'}


class RoundedStudioFrame(QObject):
    """Keep native painting/hit testing aligned with the visible glass frame."""

    def __init__(self, window, view):
        super().__init__(window)
        self.window, self.view = window, view
        window.installEventFilter(self)
        view.installEventFilter(self)
        self.refresh()

    def refresh(self):
        window = self.window
        if window.isMaximized() or window.isFullScreen():
            if not window.mask().isEmpty():
                window.clearMask()
            return
        path = QPainterPath()
        radius = 14 * self.view.zoomFactor()
        path.addRoundedRect(QRectF(window.rect()), radius, radius)
        mask = QRegion(path.toFillPolygon().toPolygon())
        if window.mask() != mask:
            window.setMask(mask)

    def eventFilter(self, watched, event):
        # Escape first closes the visible HTML dialog. Outside a dialog the
        # existing application stop shortcut retains its normal behavior.
        if (event.type() == QEvent.ShortcutOverride and event.key() == Qt.Key_Escape
                and getattr(self.window, 'web_modal_open', False)):
            event.accept()
            return True
        if event.type() in (QEvent.Resize, QEvent.Show, QEvent.WindowStateChange):
            self.refresh()
        return False


def combo_state(widget):
    options = []
    for index in range(widget.count()):
        item = widget.model().item(index)
        options.append({'label': widget.itemText(index), 'enabled': bool(item is None or item.isEnabled())})
    return {'index': widget.currentIndex(), 'options': options, 'enabled': widget.isEnabled()}


class StudioPage(QWebEnginePage):
    def __init__(self, profile, url, parent):
        super().__init__(profile, parent)
        self.entry = url
        self.errors = []
        self.featurePermissionRequested.connect(lambda origin, feature:
            self.setFeaturePermission(origin, feature, QWebEnginePage.PermissionDeniedByUser))

    def acceptNavigationRequest(self, url, kind, main_frame):
        return main_frame and (url == self.entry or url.toString() == 'about:blank')

    def createWindow(self, kind):
        return None

    def javaScriptConsoleMessage(self, level, message, line, source):
        # Console messages can contain form input; retain only location/level.
        if level == QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel:
            self.errors.append({'line': line, 'source': QUrl(source).fileName()})
            self.errors = self.errors[-20:]


class StudioBridge(QObject):
    stateChanged = Signal(str)
    notice = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.ready = False
        self.connected = False
        self._last = ''
        # Immutable for the lifetime of this process. A frozen build reads
        # release-manifest.json from disk, which need not run on every click.
        self._version = installed_version()
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.push)

    @Slot()
    def initialize(self):
        self.connected = True
        self.window.web_modal_open = False
        self.push(force=True)
        self.timer.start()

    @Slot()
    def rendered(self):
        self.ready = True

    def combo_widget(self, key):
        if key == 'output' and not self.window.cloud and self.window.settings.route_mode in ('independent', 'dubbing_compat'):
            return self.window.output_route
        return getattr(self.window, COMBOS[key])

    def selected_receiver(self):
        w = self.window
        if w.requires_independent_feed or w.audio_sink is not None:
            return w.selected_feed_capture()
        pair = w.selected_standard_route()
        return pair[1] if pair else None

    def readiness_state(self):
        """Describe the controller's actual prerequisites without starting a worker."""
        w = self.window
        if getattr(w, 'natural_mode', None) and w.natural_mode.selected:
            return w.natural_mode.readiness()
        model_ready = w.model_ready(w.selected) and w.entitlements.model(w.selected.id)
        selected_input = w.selected_audio_device(w.mic, 'input')
        selected_output = w.selected_audio_device(w.output, 'output')
        input_ready = bool(selected_input)
        if w.requires_independent_feed or w.settings.route_mode in ('voicemeeter', 'cable'):
            input_ready = input_ready and w.selectable_input(selected_input)
        output_ready = (w.feed_route_ready() if w.requires_independent_feed or w.audio_sink is not None
                        else selected_output is not None)
        if w.settings.route_mode in ('voicemeeter', 'cable') and not w.cloud:
            output_ready = output_ready and w.audio_sink is None
        monitor_ready = not w.monitor.currentData() or w.selected_audio_device(w.monitor, 'output') is not None
        output_ready = bool(output_ready and monitor_ready)
        runtime_ready, runtime_reason = True, '推理组件已准备。'
        if not w.cloud:
            try:
                names = [a.get('name', '') for a in w.accelerators] or ['']
                w.registry.select(w.settings.component, names)
            except (OSError, ValueError, RuntimeError) as error:
                runtime_ready, runtime_reason = False, str(error)
        missing = []
        if not w.cloud:
            for relative, title in [('hubert_base/config.json', 'HuBERT 公共底模'),
                                    ('rmvpe/rmvpe.pt', 'RMVPE 音高底模')]:
                if not (w.registry.assets / relative).is_file():
                    missing.append(title)
        required = w.runtime_resources_required()
        pending = bool(getattr(w.registry, 'resource_pending', False))
        resources_ready = not (missing or required or pending)
        resources_reason = ('需要准备：' + '、'.join(missing) if missing else
                            '运行资源等待完整校验。' if pending else
                            '需要准备或修复运行资源。' if required else '公共底模已准备。')
        return {
            'model': {'ready': bool(model_ready), 'reason': '音色已在本机准备。' if model_ready else '当前音色尚未准备，请导入模型文件。'},
            'input': {'ready': bool(input_ready), 'reason': '输入麦克风已选择。' if input_ready else '请选择当前可用的实体麦克风。'},
            'output': {'ready': output_ready, 'reason': '输出线路已选择；开始时会核验通道。' if output_ready else
                       '所选监听设备当前不可用，请重新连接或选择监听设备。' if not monitor_ready else
                       '请选择可用的变声输出，并在线路配置中确认应用接收端。'},
            'runtime': {'ready': runtime_ready, 'reason': runtime_reason},
            'resources': {'ready': resources_ready, 'reason': resources_reason, 'missing': missing,
                          'required': required, 'pending': pending},
        }

    def preview_state(self):
        w = self.window
        identity = getattr(w, 'preview_model_id', None)
        position = duration = 0.0
        player = getattr(getattr(w, '_preview_player', None), 'player', None)
        if identity and player is not None:
            try:
                position = max(0, player.position()) / 1000
                duration = max(0, player.duration()) / 1000
            except RuntimeError:
                pass
        return {'id': identity, 'phase': getattr(w, 'preview_phase', 'idle'),
                'position': position, 'duration': duration, 'error': getattr(w, 'preview_error', '')}

    def run_state(self, readiness):
        w = self.window
        states = [('stopping', w.stopping, '正在停止处理并释放音频设备，请稍候。'),
                  ('checking', getattr(getattr(w, 'speaker_focus', None), 'busy', False), '正在录入声纹。'),
                  ('checking', w.device_scenes.state['busy'], '正在切换电脑声音设备，请等待设置完成。'),
                  ('resources', w.resource_dialog is not None, '正在准备运行资源，可随时暂停。'),
                  ('probing', w.probing, '正在检测音频设备与推理组件，可取消检测。'),
                  ('checking', w.route_checking, '正在检查音频通道，可取消检查。'),
                  ('loading', w.loading, '正在加载当前音色，可取消加载。'),
                  ('running', w.running, '正在变声，可停止处理。')]
        for phase, active, reason in states:
            if active:
                break
        else:
            phase = 'error' if getattr(w, 'last_run_error', '') else 'idle'
            reason = getattr(w, 'last_run_error', '') or next(
                (readiness[key]['reason'] for key in ('model', 'runtime', 'resources', 'input', 'output')
                 if not readiness[key]['ready']), '设备与音色已准备，可以开始变声。')
        return {'active': any(bool(active) for _, active, _ in states), 'running': w.running,
                'enabled': w.global_start_button.isEnabled(), 'text': w.global_start_button.text(),
                'status': w.status_badge.text(), 'phase': phase, 'reason': reason}

    def snapshot(self):
        w = self.window
        rack = w.noise_rack_panel
        health = getattr(w, 'last_audio_health', {}) if w.running else {}
        if w.natural_mode.selected:
            health = {**health, 'block_ms': 120, 'dropped': health.get('capture_dropped'),
                      'monitor_underruns': (health.get('monitor') or {}).get('underruns')}
        from .quality_settings import LATENCY_PROFILES
        entitlements = w.entitlements
        # An entitled control can still be disabled while the audio engine is busy.
        membership = {feature: entitlements.feature(feature)
                      for feature in ('advanced_tuning', 'presets', 'recording')}
        sliders = {}
        for key, name in SLIDERS.items():
            row = getattr(w, name)
            sliders[key] = {'value': row.value(), 'min': row.slider.minimum()/row.factor,
                            'max': row.slider.maximum()/row.factor, 'step': 1/row.factor,
                            'enabled': row.isEnabled()}
        combos = {key: combo_state(self.combo_widget(key)) for key, name in COMBOS.items() if hasattr(w, name)}
        if w.natural_mode.selected and w.monitor.count() and w.monitor.itemData(0) == '':
            combos['monitor']['options'][0]['label'] = '自动匹配当前耳机'
        # Preview output uses its existing explicit physical-output selection.
        if hasattr(w, 'preview_output'):
            combos['preview_output'] = combo_state(w.preview_output)
        checks = {key: {'value': getattr(w, name).isChecked(), 'enabled': getattr(w, name).isEnabled()}
                  for key, name in CHECKS.items()}
        checks['pitch'] = {'value': w.pitch_protection.currentData() != 'off', 'enabled': w.pitch_protection.isEnabled()}
        if rack:
            for key, control in [('enhance', rack.enabled), ('guard', rack.output_guard)]:
                checks[key] = {'value': control.isChecked(), 'enabled': control.isEnabled()}
            combos['rack_mode'] = combo_state(rack.algorithm)
            for key, control in [('gate', rack.threshold), ('rack_strength', rack.strength)]:
                sliders[key] = {'value': control.value(), 'min': control.minimum(), 'max': control.maximum(),
                                'step': 1, 'enabled': control.isEnabled()}
        else:
            checks.update({key: {'value': False, 'enabled': False} for key in ('enhance', 'guard')})
            combos['rack_mode'] = {'options': [], 'index': -1, 'enabled': False}
            sliders.update({key: {'value': default, 'min': low, 'max': high, 'step': 1, 'enabled': False}
                for key, default, low, high in [('gate', -55, -60, -30), ('rack_strength', 25, 0, 100)]})
        voices = []
        try:
            from .voice_metadata import voice_details
        except ImportError:
            voice_details = lambda model: {}
        # Retain compatibility metadata on disk without advertising unavailable downloads.
        public_library = not w.cloud and any(
            m.id in ('rvc_0b26f0d3050200b28f36', 'rvc_ff9290ae9a9674d23459')
            and w.model_ready(m) for m in w.models)
        from .personal_voices import is_personal
        for model in w.models:
            if public_library and not (w.model_ready(model) or model.preview or model.id == w.selected.id):
                continue
            avatar = model.avatar if model.avatar and Path(model.avatar).name == model.avatar else None
            info = voice_details(model)
            personal = is_personal(model.id)
            reference = personal and model.version == 'xvc'
            if personal:
                info.update(traits=[model.subtitle, '本机保存'], source_name='我的音色',
                            review_label='本机导入', license=model.rights, source_status='local',
                            preview_origin='reference' if reference else 'unavailable',
                            preview_available=reference, preview_duration=max(0,(model.size_bytes-44)/32000) if reference else 0)
            preview = model.preview if model.preview and Path(model.preview).name == model.preview else None
            voices.append({'id': model.id, 'name': model.name, 'short': model.name.split('-', 1)[-1],
                'desc': model.subtitle or model.description, 'downloaded': w.model_ready(model),
                'personal': personal, 'kind': 'reference' if reference else 'rvc',
                'indexed': bool(model.index),
                'free': model.free, 'fav': w.library_preferences.favorite(model.id),
                'note': w.library_preferences.note(model.id), 'allowed': entitlements.model(model.id),
                'avatar': '../avatars/'+avatar if avatar else '', 'action': w.model_action_text(model),
                'aliases': list(dict.fromkeys([*model.aliases, *info.get('aliases', [])])),
                'category': info.get('category', model.category), 'gender': model.gender,
                'preview_available': reference or bool(preview and (app_root()/'data/previews'/preview).is_file()
                                          and info.get('preview_available', True)),
                'info': info})
        readiness = self.readiness_state()
        account = w.account_panel
        # Open-source build: there is no paid tier, so no plan data reaches the UI.
        plans = []
        receiver = self.selected_receiver()
        return {'version': self._version, 'page': PAGES[w.pages.currentIndex()],
            'voice_engine': w.natural_mode.snapshot(),
            'personal': w.personal.snapshot(),
            'ear_return': w.natural_mode.monitor_snapshot(),
            'speaker_focus': w.speaker_focus.snapshot() if getattr(w, 'speaker_focus', None) else {},
            'maximized': w.isMaximized() or w.isFullScreen(),
            'sliders': sliders, 'combos': combos, 'checks': checks, 'voices': voices,
            'membership': membership,
            'selected': w.selected.id, 'appearance': {'mode': w.appearance_store.mode,
                'reduced': w.appearance_store.reduced_motion, 'solid': w.appearance_store.reduced_transparency},
            'run': self.run_state(readiness), 'readiness': readiness,
            'level': w.output_meter.value(), 'output_hint': w.output_meter.toolTip(),
            'footer': w.footer_label.text(), 'message': w.action_note.text(),
            'health': w.health_label.text(), 'model_status': w.model_status.text(),
            'execution': w.execution_status.text(), 'gpu': w.gpu_label.text(),
            'quality': {'component': w.settings.component, 'precision': w.settings.inference_precision,
                        'context': w.settings.extra_time, 'has_index': w.has_voice_index(),
                        'profiles': [{'ms': ms, 'name': name, 'hint': hint} for ms, name, _, _, hint in LATENCY_PROFILES],
                        'block_ms': health.get('block_ms', round(w.settings.block_time*1000)),
                        **{key: health.get(key) for key in ('infer_ms', 'underruns', 'dropped', 'monitor_underruns')}},
            'audio_scenes': w.device_scenes.snapshot(),
            'components': [{'id': c.id, 'name': c.name, 'available': c.available} for c in w.registry.components],
            'independent_feed': w.requires_independent_feed,
            'local_listen': not w.cloud and w.settings.route_mode in ('independent', 'dubbing_compat') and w.audio_sink is None and not w.requires_independent_feed,
            'receiver': receiver['name'] if receiver else '尚未选用声域虚拟麦' if w.requires_independent_feed else '尚未确认配对的录音端',
            'receiver_ready': receiver is not None,
            'route_hint': ' '.join(filter(None, [w.input_identity_hint.text(), w.virtual_hint.text()])),
            'rack_hint': rack.hint.text() if rack else '此运行环境使用基础麦克风降噪。',
            'rack_status': rack.runtime_status.text() if rack else '',
            'rack_mode': rack.algorithm.currentData() if rack else 'soft_gate',
            'rack_measure': bool(rack and rack.measure.isEnabled()),
            'account': {'identity': '开源版 · 开箱即用', 'logged': True, 'busy': False,
                        'status': '全部音色与功能直接可用。'},
            'plans': plans, 'record': {'enabled': w.record_button.isEnabled(), 'active': w.recording},
            'download': {key: (w.model_download_state or {}).get(key) for key in ('phase', 'id', 'received', 'total')},
            'preview': w.preview_playing, 'preview_state': self.preview_state()}

    @Slot()
    def push(self, force=False):
        if not self.connected:
            return
        if not force and self.window.isMinimized():
            return
        data = json.dumps(self.snapshot(), ensure_ascii=False, separators=(',', ':'))
        if force or data != self._last:
            self._last = data
            self.stateChanged.emit(data)

    @staticmethod
    def _index(widget, value):
        if type(value) is not int or not 0 <= value < widget.count():
            raise ValueError('选择项已更新，请重新选择')
        item = widget.model().item(value)
        if not widget.isEnabled() or (item is not None and not item.isEnabled()):
            raise ValueError(widget.toolTip() or '当前状态暂不可调整此项')
        widget.setCurrentIndex(value)

    @Slot(str)
    def dispatch(self, raw):
        if not self.ready or len(raw) > 8192:
            return
        request = None
        try:
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError('操作格式无效')
            self._dispatch(request)
        except (ValueError, TypeError, KeyError, OSError) as error:
            if (isinstance(request, dict) and request.get('action') == 'personal'
                    and request.get('operation') == 'import' and not self.window.personal.busy):
                self.window.personal.phase = 'error'
                self.window.personal.message = str(error)[:240]
            else:
                self.notice.emit(str(error)[:400])
        self.push(force=True)

    def _dispatch(self, r):
        w, action = self.window, r.get('action')
        key, value = r.get('key'), r.get('value')
        focus = getattr(w, 'speaker_focus', None)
        if w.personal.busy and action not in ('modal_state','window','page'):
            raise ValueError('正在本机校验音色，请稍候。')
        if focus and focus.busy and action not in ('speaker_focus', 'modal_state', 'window'):
            raise ValueError('请先完成或取消声纹录入。')
        if w.device_scenes.state['busy'] and action not in ('page', 'window', 'modal_state', 'audio_scene', 'export', 'appearance', 'open_data'):
            raise ValueError('正在切换声音设备，请等待完成。')
        if action == 'personal':
            w.personal.dispatch(r)
        elif action == 'speaker_focus':
            if not focus:
                raise ValueError('当前窗口不支持声纹录入。')
            focus.dispatch(value)
        elif action == 'page':
            if value not in PAGES: raise ValueError('页面无效')
            w.show_page(PAGES.index(value))
        elif action == 'modal_state':
            if type(value) is not bool: raise ValueError('窗口状态无效')
            w.web_modal_open = value
        elif action == 'slider':
            if key in ('gate', 'rack_strength') and w.noise_rack_panel is None:
                raise ValueError('当前环境未启用内置机架')
            control = getattr(w, SLIDERS[key]).slider if key in SLIDERS else {
                'gate': w.noise_rack_panel.threshold, 'rack_strength': w.noise_rack_panel.strength}.get(key)
            if control is None or not control.isEnabled(): raise ValueError('请先停止变声或检查此功能权限')
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value): raise ValueError('参数无效')
            factor = getattr(w, SLIDERS[key]).factor if key in SLIDERS else 1
            number = round(value*factor)
            if not control.minimum() <= number <= control.maximum(): raise ValueError('参数超出范围')
            control.setValue(number)
        elif action == 'voice_direction':
            w.apply_voice_direction(value)
        elif action == 'voice_engine':
            w.natural_mode.choose(value)
        elif action == 'audio_scene':
            w.device_scenes.dispatch(r)
        elif action == 'workstation_quality':
            w.apply_workstation_quality()
        elif action == 'lightweight_quality':
            w.apply_workstation_quality(lightweight=True)
        elif action == 'combo':
            if key == 'rack_mode' and w.noise_rack_panel is None: raise ValueError('当前环境未启用内置机架')
            control = w.noise_rack_panel.algorithm if key == 'rack_mode' else self.combo_widget(key) if key in COMBOS else getattr(w, 'preview_output', None) if key == 'preview_output' else None
            if control is None: raise ValueError('选择项无效')
            reapply = key == 'profile' and control.currentIndex() == value
            self._index(control, value)
            if reapply:
                w.apply_latency_profile()
        elif action == 'check':
            if type(value) is not bool: raise ValueError('开关值无效')
            if key in ('enhance', 'guard') and w.noise_rack_panel is None: raise ValueError('当前环境未启用内置机架')
            if key == 'pitch':
                self._index(w.pitch_protection, max(0, w.pitch_protection.findData('natural' if value else 'off')))
            else:
                control = getattr(w, CHECKS[key]) if key in CHECKS else {'enhance': w.noise_rack_panel.enabled, 'guard': w.noise_rack_panel.output_guard}.get(key)
                if control is None or not control.isEnabled(): raise ValueError('当前状态暂不可调整此项')
                control.setChecked(value)
        elif action == 'appearance':
            from .liquid_ui import set_appearance
            if key not in ('mode', 'reduced_motion', 'reduced_transparency'): raise ValueError('外观选项无效')
            if (key == 'mode' and value not in ('light', 'dark')) or (key != 'mode' and type(value) is not bool): raise ValueError('外观值无效')
            set_appearance(w, **{key: value})
        elif action in ('use', 'preview', 'download', 'favorite', 'note'):
            model = next((model for model in w.models if model.id == r.get('id', w.selected.id)), None)
            if model is None: raise ValueError('音色目录已更新')
            if action == 'use': w.select_model(model)
            elif action == 'preview': w.preview_voice(model)
            elif action == 'download':
                from .personal_voices import is_personal
                if is_personal(model.id):
                    raise ValueError('本机音色只从文件导入。')
                if w.entitlements.model(model.id): w.download_selected(model)
                else: w.show_page(2)
            else:
                if action == 'favorite':
                    if type(value) is not bool: raise ValueError('收藏值无效')
                    w.library_preferences.update(model.id, favorite=value)
                else: w.library_preferences.update(model.id, note=value)
                w.render_library()
        elif action in ('login', 'purchase'):
            # Open-source build: no account, no checkout.
            w.action_note.setText('全部音色与功能直接可用。')
        elif action == 'component_location':
            if value not in {c.id for c in w.registry.components}: raise ValueError('组件无效')
            if w.running or w.loading or w.stopping: raise ValueError('请先停止变声')
            w.locate_component(value)
        elif action == 'window':
            if value == 'close': w.close()
            elif value == 'minimize': w.showMinimized()
            elif value == 'maximize': w.showNormal() if w.isMaximized() else w.showMaximized()
            elif value == 'drag' and w.windowHandle(): w.windowHandle().startSystemMove()
        elif action == 'resize':
            edges = {'left': Qt.LeftEdge, 'right': Qt.RightEdge, 'top': Qt.TopEdge, 'bottom': Qt.BottomEdge,
                     'top_left': Qt.TopEdge|Qt.LeftEdge, 'top_right': Qt.TopEdge|Qt.RightEdge,
                     'bottom_left': Qt.BottomEdge|Qt.LeftEdge, 'bottom_right': Qt.BottomEdge|Qt.RightEdge}
            if value not in edges: raise ValueError('窗口边缘无效')
            if w.windowHandle() and not w.isMaximized(): w.windowHandle().startSystemResize(edges[value])
        else:
            actions = {'run': w.toggle_start, 'stop': w.stop, 'detect': w.probe,
                'preset': w.save_preset, 'apply_preset': w.apply_preset,
                'calibrate': lambda: w.noise_rack_panel.measure.click(),
                'diagnostics': w.show_audio_setup, 'export': w.export_diagnostics,
                'qq': w.open_support, 'ear_return': w.toggle_ear_return,
                'tray': w.to_tray, 'legal': w.show_usage_privacy, 'stop_preview': w.stop_preview,
                'reset': w.reset_tuning, 'refresh_preview': w.refresh_preview_outputs,
                 'assets_location': w.locate_assets, 'pause_download': w.pause_download,
                 'import_models': w.import_model_folder}
            if action == 'open_data':
                folder = user_root().resolve()
                folder.mkdir(parents=True, exist_ok=True)
                if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                    raise ValueError('无法打开本地数据目录：' + str(folder))
            elif action == 'copy':
                receiver = self.selected_receiver()
                if receiver is None:
                    raise ValueError('请先选择已识别的虚拟录音端')
                QApplication.clipboard().setText(receiver['name'])
                self.notice.emit('已复制应用麦克风名称')
            elif action in actions: actions[action]()
            else: raise ValueError('不支持此操作')


def apply_studio_background(window):
    if WINDOWS_STUDIO_SURFACE:
        mode = window.appearance_store.mode
        color = QColor(STUDIO_SURFACE_COLORS[mode])
        page = window.web_studio.page()
        if page.backgroundColor() != color:
            page.setBackgroundColor(color)
        # Install both backing colours once. Only the top-level window needs
        # to refresh its matching rule, not the hidden Qt controller tree.
        rules = ''.join(
            f'\nQMainWindow[studioSurface="{key}"] {{ background: {value}; }}'
            for key, value in STUDIO_SURFACE_COLORS.items())
        changed = window.property('studioSurface') != mode
        if changed:
            window.setProperty('studioSurface', mode)
        if not window.styleSheet().endswith(rules):
            window.setStyleSheet(window.styleSheet() + rules)
        elif changed:
            style = window.style()
            style.unpolish(window)
            style.polish(window)
            window.update()
    else:
        rule = '\nQMainWindow { background: transparent; }'
        if not window.styleSheet().endswith(rule):
            window.setStyleSheet(window.styleSheet() + rule)


def install_glass_layer(page):
    # The full-size backdrop is painted independently of the interactive
    # foreground, so a backdrop tile can never contain the app's controls.
    script = QWebEngineScript()
    script.setName('voxmod-glass-background')
    script.setInjectionPoint(QWebEngineScript.DocumentReady)
    script.setWorldId(QWebEngineScript.ApplicationWorld)
    script.setSourceCode('''
        const frame = document.querySelector('#voxmod-liquid-studio .sg-window');
        if (frame) {
            const backdrop = document.createElement('div');
            backdrop.className = 'sg-window-backdrop';
            backdrop.setAttribute('aria-hidden', 'true');
            frame.before(backdrop);
            document.documentElement.classList.add('voxmod-layered-glass');
        }
    ''')
    page.scripts().insert(script)


def install_web_studio(window, *, bridge_type=StudioBridge):
    if hasattr(window, 'web_studio'):
        return window.web_studio
    folder = app_root()/'data/ui'
    # The generated digest module is bundled inside the signed GUI executable.
    from .studio_assets import ASSET_SHA256
    for name, digest in ASSET_SHA256.items():
        path = folder/name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise RuntimeError(PRODUCT_NAME + '界面资源校验失败，请使用完整安装包修复：'+name)
    # Establish the native frame before WebEngine creates its rendering surface.
    window.setWindowFlag(Qt.FramelessWindowHint, True)
    window.setAttribute(Qt.WA_TranslucentBackground, not WINDOWS_STUDIO_SURFACE)
    url = QUrl.fromLocalFile(str(folder/'studio.html'))
    view = QWebEngineView(window)
    profile = QWebEngineProfile(window)  # outlives its page; off-the-record
    page = StudioPage(profile, url, view)
    if not WINDOWS_STUDIO_SURFACE:
        view.setStyleSheet('background: transparent;')
        page.setBackgroundColor(QColor(Qt.transparent))
    view.setPage(page)
    for setting in (QWebEngineSettings.LocalContentCanAccessRemoteUrls,
                    QWebEngineSettings.JavascriptCanOpenWindows,
                    QWebEngineSettings.JavascriptCanAccessClipboard,
                    QWebEngineSettings.ScreenCaptureEnabled):
        page.settings().setAttribute(setting, False)
    bridge = bridge_type(window)
    channel = QWebChannel(page)
    channel.registerObject('studio', bridge)
    page.setWebChannel(channel)
    def display_failed(*args):
        bridge.timer.stop()
        if hasattr(window, 'stop_audio'):
            window.stop_audio()
        else:
            window.stop()
        QMessageBox.critical(window, PRODUCT_NAME + '界面未能启动', '显示组件未能正常运行，请重新打开应用；若仍失败，请使用完整安装包修复。音频处理已停止。')
    page.renderProcessTerminated.connect(display_failed)
    page.loadFinished.connect(lambda ok: None if ok else display_failed())
    # Keep native controls (and all established validation/signals) alive but
    # never present the approximate QSS shell as a visual fallback.
    old = window.takeCentralWidget()
    old.setParent(window);old.hide()
    window._controller_root = old
    window.web_studio, window.web_bridge = view, bridge
    window._web_profile, window._web_channel = profile, channel
    apply_studio_background(window)
    window.setCentralWidget(view)
    window._rounded_studio_frame = RoundedStudioFrame(window, view)
    window.setMinimumSize(980, 680)
    view.setContextMenuPolicy(Qt.NoContextMenu)
    view.load(url)
    return view


def present_web_studio(window):
    """Present the initial native surface, including Windows background launches.

    A live DOM/WebChannel is not evidence that the first compositor frame has
    been submitted. Explicit presentation also keeps the existing renderer and
    all approved CSS; it never switches to a simplified visual implementation.
    """
    if window.isVisible() and hasattr(window, 'web_studio'):
        window.web_studio.show()
        window.raise_()
        window.activateWindow()
        window.web_studio.page().setVisible(True)
