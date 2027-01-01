"""Selectable X-VC reference voices sharing the main window and audio lock."""
import json
from pathlib import Path
import sys
import time

from PySide6.QtCore import QObject, QProcess
from .domain import app_root, atomic_json, user_root, NUOMI_ID


def availability(root=None, *, reference=None, engine_only=False):
    root = Path(root or app_root())
    import importlib.metadata
    from .xvc_engine import XvcAssets, CHECKPOINT_BYTES
    assets = XvcAssets.default(root)
    paths = [root / '.experiments/xvc-env/Scripts/python.exe',
             root / '.experiments/xvc-env/import-verification.json',
             root / 'src/voice_studio/xvc_worker_entry.py',
             *assets.required_paths().values()]
    if not engine_only:
        paths.append(Path(reference) if reference else root / 'data/previews/rvc_1e06a35d8669464f72e4-preview4.wav')
    try:
        ready = (not getattr(sys, 'frozen', False) and all(p.is_file() for p in paths)
                 and assets.checkpoint.stat().st_size == CHECKPOINT_BYTES)
    except OSError:
        ready = False
    if ready:
        try:
            if '+cpu' in importlib.metadata.version('torch'):
                return dict(ready=False, reason='当前安装的是轻量版。参考音色需安装 NVIDIA 显卡版。')
        except importlib.metadata.PackageNotFoundError:
            ready = False
    return dict(ready=ready, reason='' if ready else '请安装 X-VC 参考音色组件，并选择一段已导入的录音。')


def make_bridge(parent):
    from .xvc_bridge import XvcBridge
    return XvcBridge(parent)


class NaturalMode(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.bridge = window, None
        self.available = self.check_availability()
        self.monitor_only = False
        self.selected = self.available['ready'] and not window.cloud
        self.last_report = None
        self.monitor_active = self.monitor_requested = self.monitor_pending = False
        self.monitor_message = ''
        path = user_root() / 'voice-engine.json'
        try:
            if path.stat().st_size <= 1024:
                saved = json.loads(path.read_text(encoding='utf-8'))
                choice = saved.get('selected')
                if saved.get('reference_id') and not self.reference:
                    choice = 'library'
                if choice in ('natural', 'library'):
                    self.selected = choice == 'natural' and not window.cloud
        except (OSError, ValueError, AttributeError):
            pass

        if self.reference:
            self.selected = not window.cloud

    @property
    def reference(self):
        model = self.window.selected
        return model if model.version == 'xvc' else None

    def check_availability(self):
        if self.reference:
            return availability(reference=self.reference.weights)
        return availability()

    def game_output(self):
        w = self.window
        if w.audio_sink and w.audio_sink.get('kind') == 'voxmod-audio-feed-v1' and w.feed_route_ready():
            return dict(w.audio_sink)
        if not w.audio_sink:
            pair = w.selected_standard_route()
            if pair:
                return {'kind':'paired-wasapi','output_key':pair[0]['key']}
        return None

    @property
    def active(self):
        return bool(self.bridge and self.bridge.active)

    def choose(self, value):
        w = self.window
        if value not in ('natural', 'library'):
            raise ValueError('变声模式无效')
        if (w.running or w.loading or w.stopping or w.probing or w.route_checking or self.active
                or w.resource_dialog is not None or w.device_scenes.state['busy']):
            raise ValueError('请先停止变声并完成当前操作，再切换模式。')
        if value == 'natural' and w.cloud:
            raise ValueError('X-VC 参考音色需要本地 NVIDIA 显卡。')
        if value == 'library' and self.reference:
            fallback = next((m for m in w.models if m.version != 'xvc' and m.installed), None)
            if fallback is None:
                raise ValueError('尚未安装 RVC 音色，请先导入一个 .pth 模型。')
            w.select_model(fallback)
            return
        self.available = self.check_availability()
        atomic_json(user_root() / 'voice-engine.json', {'selected': value,
                    'reference_id': self.reference.id if self.reference else None})
        w.parameter_timer.stop()
        w.stop_preview()
        self.selected = value == 'natural'
        w.last_run_error = ''
        if not self.selected:
            w.apply_entitlements()
            if w.noise_rack_panel:
                w.noise_rack_panel.setEnabled(True)
        w.update_actions()

    def readiness(self):
        w = self.window
        mic = w.selected_audio_device(w.mic, 'input')
        physical = bool(mic and mic.get('classification') == 'physical'
                        and mic.get('identity_status') == 'resolved'
                        and mic.get('endpoint_flow') == 1 and mic.get('hostapi_name') == 'Windows WASAPI')
        route = self.game_output()
        can_listen = self.monitor_only or self.monitor_requested
        output_ready = bool(route or can_listen)
        return {
            'model': {'ready': self.available['ready'], 'reason': '参考录音已准备。' if self.available['ready'] else self.available['reason']},
            'input': {'ready': physical, 'reason': '实体麦克风已选择。' if physical else '请选择已确认的 WASAPI 实体麦克风。'},
            'output': {'ready': output_ready, 'reason': '启动时将核验虚拟麦配对。' if route else
                       '仅耳返，声音只送到你的耳机。' if can_listen else '请选择 VB-CABLE、Voicemeeter 或专用虚拟麦。只试听可点耳返。'},
            'runtime': {'ready': self.available['ready'], 'reason': 'X-VC 本地 CUDA 引擎已准备。' if self.available['ready'] else self.available['reason']},
            'resources': {'ready': self.available['ready'], 'reason': '启动时完整校验模型，随后预热。', 'missing': [], 'required': False, 'pending': False},
        }

    def sync_controls(self):
        if not self.selected:
            return
        w = self.window
        active = (w.running or w.loading or w.stopping or w.probing or w.route_checking or self.active
                  or w.resource_dialog is not None or w.device_scenes.state['busy'])
        ready = all(row['ready'] for row in self.readiness().values())
        caption = ('正在停止…' if w.stopping else '正在准备音色…' if w.loading else
                   '正在变声' if w.running else '开始变声')
        for control in (w.start_button, w.global_start_button):
            control.setText(caption)
            control.setEnabled(not active and ready)
        for name in ('pitch', 'formant', 'index_rate', 'rms_mix', 'output_gain', 'pitch_protection', 'tail_protection',
                     'content_context', 'input_noise', 'output_noise', 'denoise_strength', 'profile',
                     'component_choice', 'device_choice', 'monitor', 'gpu_activity_diagnostics', 'record_button'):
            getattr(w, name).setEnabled(False)
        if w.noise_rack_panel:
            w.noise_rack_panel.setEnabled(False)
        monitor_busy = w.loading or w.stopping or w.probing or w.route_checking or w.device_scenes.state['busy']
        w.record_button.setEnabled(not monitor_busy and not self.monitor_pending and self.available['ready'])
        w.monitor.setEnabled(not active)
        if not active:
            w.action_note.setText(next((r['reason'] for r in self.readiness().values() if not r['ready']),
                '将你的语音转换为当前参考音色，游戏里请选择对应的虚拟麦克风。'))

    def start(self):
        w = self.window
        if w.running or w.loading or w.stopping or w.probing or w.route_checking or self.active:
            return False
        try:
            self.available = self.check_availability()
            missing = next((r['reason'] for r in self.readiness().values() if not r['ready']), None)
            if missing:
                raise ValueError(missing)
            focus = getattr(w, 'speaker_focus', None)
            options = {'speaker_focus': True} if focus is not None and focus.requested() else {}
            options['hum_filter'] = w.settings.hum_filter
            if self.reference:
                options['reference_id'] = self.reference.id
            sink = self.game_output()
            monitor_key = self.preferred_monitor() if self.monitor_requested else None
            self.monitor_only = not sink and bool(monitor_key)
            if self.monitor_only:
                sink = {'kind':'monitor-only','output_key':monitor_key}
                monitor_key = None
            if not sink:
                raise ValueError('请先选择一条可用的音频线路。')
            w.stop_preview()
            w.parameter_timer.stop()
            # An idle RVC worker retains its cached CUDA model. Exit it before
            # loading X-VC, then create a fresh bridge for a future library run.
            previous = w.bridge
            if previous.process.state() != QProcess.NotRunning:
                if previous.state != 'idle':
                    raise ValueError('请先停止旧变声进程，再启动参考音色。')
                previous.blockSignals(True)
                previous.close()
                if previous.process.state() != QProcess.NotRunning:
                    previous.blockSignals(False)
                    raise RuntimeError('旧变声进程尚未退出，请稍后重试。')
                from .bridge import WorkerBridge
                w.bridge = WorkerBridge(w)
                w.bridge.message.connect(w.on_worker)
                w.bridge.failed.connect(w.on_bridge_failed)
                w.bridge.busy.connect(w.set_busy)
                previous.deleteLater()
            if self.bridge is None:
                self.bridge = make_bridge(w)
                self.bridge.message.connect(self.handle)
                self.bridge.failed.connect(w.on_bridge_failed)
                self.bridge.busy.connect(w.set_busy)
            w.loading = True
            w.last_audio_health = {}
            w.last_run_error = ''
            w.startup_started = time.monotonic()
            w.startup_message = '正在校验、加载并预热 X-VC 参考音色'
            w.update_actions()
            mic = w.selected_audio_device(w.mic, 'input')
            result = self.bridge.start(mic['key'], sink, device_index=max(0, w.settings.device_index),
                monitor_key=monitor_key,
                report_path=user_root() / 'diagnostics/xvc-last-session.json', **options)
            if not result and not self.active:
                self.monitor_only = False
                w.loading = False
                w.update_actions()
            return result
        except (OSError, ValueError, RuntimeError) as exc:
            self.monitor_only = False
            w.loading = False
            w.last_run_error = str(exc)
            w.show_error(str(exc))
            w.update_actions()
            return False

    def stop(self):
        w = self.window
        if not self.active or w.stopping:
            return False
        w.stopping = True
        w.status_badge.setText('正在停止…')
        w.action_note.setText('正在释放麦克风、虚拟麦与显存…')
        self.bridge.stop()
        w.update_actions()
        return True

    def handle(self, data):
        w = self.window
        event = data.get('event')
        if event == 'health':
            w.last_audio_health = data
            timing = data.get('completed_window_ms', {})
            p95 = timing.get('p95')
            w.infer_label.setText(f'模型处理 P95 {p95:.0f} ms' if p95 is not None else '正在收集模型处理耗时')
            w.infer_label.setToolTip('完成模型计算与音频回读的耗时；不等于完整通话延迟。')
            w.health_label.setText(f'X-VC · 120 ms 音频块 · 超时 {data.get("over_120ms_windows", 0)} · 虚拟麦送达需在游戏确认')
            if data.get('levels_available'):
                w.wave.set_level(data.get('input_level', 0), True)
                w.output_meter.setValue(min(100, round(data.get('output_level', 0) * 100)))
            w.output_meter.setToolTip('处理后送入虚拟麦的信号电平，不代表游戏已接收。')
        elif event == 'stopped':
            self.last_report = data
        elif event == 'state':
            if data.get('state') == 'stopping':
                w.running = w.loading = False
                w.stopping = True
                w.status_badge.setText('正在停止…')
                w.update_actions()
                return
            if w.stopping and data.get('state') != 'idle':
                return
            w.on_worker({**data, 'device': data.get('device', 'NVIDIA CUDA · X-VC'), 'block_ms': 120})
            if data.get('state') == 'idle':
                self.monitor_only = False
                self.monitor_active = self.monitor_requested = self.monitor_pending = False
                self.monitor_message = '耳返已关闭，开启后可听到转换后的自己。'
                w.update_actions()
            if data.get('state') == 'running':
                w.footer_label.setText('X-VC · 本机 CUDA 实时转换')
                w.execution_status.setText('X-VC · CUDA · FP32 · 120 ms 音频块')
                if self.monitor_only:
                    self.monitor_active = self.monitor_requested = True
                    self.monitor_pending = False
                    self.monitor_message = '仅本机耳返，关闭后会释放麦克风。'
                    w.action_note.setText(self.monitor_message)
                    w.update_actions()
                else:
                    w.action_note.setText('参考音色正在转换，游戏内请选择对应的虚拟麦克风。')
        elif event == 'monitor':
            self.monitor_pending = False
            self.monitor_active = data.get('state') == 'running'
            self.monitor_requested = self.monitor_active
            detail = data.get('message', '')
            if detail:
                w.add_log(detail)
            self.monitor_message = ('耳返设备不可用，请在设置中重新选择耳机；游戏变声输出继续。'
                if data.get('state') in ('failed', 'disconnected') else
                '耳返已关闭，游戏虚拟麦继续工作。' if data.get('state') == 'disabled' else
                '正在返听变声后的声音，不保存录音。')
            w.update_actions()
        else:
            w.on_worker(data)

    def snapshot(self):
        return {'selected': 'natural' if self.selected else 'library',
                'available': self.available['ready'], 'reason': self.available['reason'],
                'reference': self.reference.name if self.reference else '糯米 · 原始女声参考',
                'reference_id': self.reference.id if self.reference else NUOMI_ID,
                'personal': bool(self.reference), 'monitor_only': self.monitor_only, 'experimental': True}

    def close(self):
        return self.bridge.close() if self.bridge else True

    def preferred_monitor(self):
        w = self.window
        chosen = w.selected_audio_device(w.monitor, 'output') if w.monitor.currentData() else None
        if w.monitor.currentData() and chosen is None:
            raise ValueError('之前选择的耳返耳机当前不可用，请重新连接或明确选择另一设备。')
        if chosen is None:
            mic = w.selected_audio_device(w.mic, 'input') or {}
            group = mic.get('hardware_group')
            peers = [r for r in w.devices if group and r.get('hardware_group') == group
                     and r.get('hostapi_name') == 'Windows WASAPI' and r.get('classification') == 'physical'
                     and r.get('identity_status') == 'resolved' and r.get('endpoint_flow') == 0]
            if len(peers) != 1:
                raise ValueError('请先在音频与设备中选择耳返耳机。')
            chosen = peers[0]
            index = w.monitor.findData(chosen['key'])
            if index < 0:
                raise ValueError('耳返耳机当前不可用，请刷新设备。')
            w.monitor.setCurrentIndex(index)
        if (chosen.get('classification') != 'physical' or chosen.get('identity_status') != 'resolved'
                or chosen.get('endpoint_flow') != 0 or chosen.get('hostapi_name') != 'Windows WASAPI'):
            raise ValueError('耳返请选择已确认的 WASAPI 实体耳机或音箱。')
        return chosen['key']

    def toggle_monitor(self):
        w = self.window
        if (self.monitor_pending or w.loading or w.stopping or w.probing or w.route_checking
                or w.device_scenes.state['busy']):
            return False
        try:
            desired = not self.monitor_requested
            key = self.preferred_monitor() if desired else ''
            self.monitor_requested, self.monitor_pending = desired, True
            if self.active and self.monitor_only and not desired:
                sent = self.stop()
            elif self.active:
                sent = self.bridge.set_monitor(key)
            else:
                sent = self.start()
            if not sent:
                self.monitor_requested = self.monitor_pending = False
            w.update_actions()
            return sent
        except (OSError, ValueError, RuntimeError) as exc:
            self.monitor_requested = self.monitor_pending = False
            w.show_error(str(exc))
            w.update_actions()
            return False

    def monitor_snapshot(self):
        w = self.window
        if self.selected:
            return {'active': self.monitor_active, 'pending': self.monitor_pending,
                    'enabled': w.record_button.isEnabled(),
                    'text': '正在切换耳返…' if self.monitor_pending else '关闭耳返' if self.monitor_active else '开启耳返',
                    'message': self.monitor_message or '只返听变声后的声音，不保存录音。'}
        return w.library_ear_return.snapshot()
