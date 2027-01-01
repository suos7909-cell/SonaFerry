"""Live headphone-return controls for every library voice, without preview audio."""
class LibraryEarReturn:
    def __init__(self, window):
        self.window = window
        self.active = self.pending = self.awaiting_start = False
        self.message = ''
        self._starting = False
        self.standalone_key = ''

    def reset(self):
        self.active = self.pending = self.awaiting_start = False
        self.standalone_key = ''
        self.message = '耳返已关闭，开启后可听到当前音色转换后的声音。'

    def _busy(self):
        w = self.window
        return (w.loading or w.stopping or w.probing or w.route_checking
                or w.resource_dialog is not None or w.device_scenes.state['busy'])

    def can_listen_locally(self):
        w = self.window
        if w.cloud or w.local or w.natural_mode.selected or not w.selected.installed or w.runtime_resources_required():
            return False
        mic = w.selected_audio_device(w.mic,'input')
        return w.verified_physical_input(mic) and mic.get('hostapi_name') == 'Windows WASAPI'

    def enabled(self):
        w = self.window
        supported = self.standalone_key or not w.running or getattr(w.bridge, 'supports_dynamic_monitor', False)
        return bool(supported and not self.pending and not self._busy() and not getattr(getattr(w,'personal',None),'busy',False)
                    and (w.running or w.start_button.isEnabled() or self.can_listen_locally()))

    def toggle(self):
        w = self.window
        if not self.enabled():
            return False
        try:
            key = '' if self.active else w.natural_mode.preferred_monitor()
            self.pending = True
            if w.running and self.standalone_key:
                w.stop()
            elif w.running:
                w.bridge.send({'command': 'monitor', 'output_key': key})
            else:
                w.settings.monitor_key = key
                w.store.save(w.settings)
                self.awaiting_start = self._starting = True
                try:
                    output = w.selected_audio_device(w.output, 'output')
                    if (not w.start_button.isEnabled() or
                            (w.audio_sink is None and w.verified_physical_output(output) and self.can_listen_locally())):
                        self.standalone_key = key
                        w.stop_preview()
                        w.start_voice()
                    else:
                        w.toggle_start()
                finally:
                    self._starting = False
                if not (w.running or self._busy()):
                    self.standalone_key = ''
                    self.pending = self.awaiting_start = False
            w.update_actions()
            return True
        except (OSError, ValueError, RuntimeError) as exc:
            if not w.running:
                self.standalone_key = ''
            self.pending = self.awaiting_start = False
            w.show_error(str(exc))
            w.update_actions()
            return False

    def handle(self, data):
        w = self.window
        if w.natural_mode.selected:
            return
        if data.get('event') == 'state' and data.get('state') == 'idle':
            self.reset()
        elif self.standalone_key and data.get('event') == 'state' and data.get('state') == 'running':
            self.active = True
            self.pending = self.awaiting_start = False
            self.message = '仅本机耳返，关闭后会释放麦克风。'
        elif (data.get('event') == 'state' and data.get('state') == 'running'
                and not getattr(w.bridge, 'supports_dynamic_monitor', False)):
            self.active = bool(w.settings.monitor_key)
            self.pending = self.awaiting_start = False
        elif data.get('event') == 'error':
            self.pending = self.awaiting_start = False
        elif data.get('event') == 'monitor' and not self.standalone_key:
            if w.stopping or not (w.running or w.loading or self.awaiting_start):
                return
            state = data.get('state')
            if state not in ('running', 'disabled', 'failed', 'disconnected'):
                return
            self.active = state == 'running'
            self.pending = self.awaiting_start = False
            detail = data.get('message')
            if detail:
                w.add_log(detail)
            self.message = ('耳返设备不可用，请重新选择或连接耳机；变声输出继续。'
                if state in ('failed', 'disconnected') else
                '耳返已关闭，虚拟麦继续工作。' if state == 'disabled' else
                '正在返听当前模型转换后的声音，不保存录音。')

    def sync_controls(self):
        w = self.window
        if w.natural_mode.selected:
            return
        if self.awaiting_start and not self._starting and not (w.running or self._busy()):
            self.pending = self.awaiting_start = False
        w.record_button.setEnabled(self.enabled())
        w.record_button.setText('正在切换耳返…' if self.pending else '关闭耳返' if self.active else '开启耳返')

    def snapshot(self):
        message = self.message or '返听当前模型转换后的声音，无需试听样品，不保存录音。'
        if not self.window.running and self.can_listen_locally() and not self.window.start_button.isEnabled():
            message = '可先用耳机在本机试听。将声音送入游戏还需配置虚拟麦克风。'
        if self.window.running and not self.standalone_key and not getattr(self.window.bridge, 'supports_dynamic_monitor', False):
            message = '当前运行组件只支持启动时耳返，请停止变声后调整耳返设备并开启。'
        return {'active': self.active, 'pending': self.pending, 'enabled': self.enabled(),
                'monitor_only': bool(self.standalone_key),
                'text': '正在切换耳返…' if self.pending else '关闭耳返' if self.active else '开启耳返',
                'message': message}
