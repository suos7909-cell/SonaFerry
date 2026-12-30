"""Qt owner of one explicitly requested local speaker enrollment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

from PySide6.QtCore import QObject, QProcess, QTimer

from . import speaker_assets
from .audio_inventory import is_physical_microphone
from .domain import app_root, user_root
from .speaker_profile import FILTER_MODES, SpeakerProfile


class SpeakerFocusController(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.profile = SpeakerProfile(user_root())
        self.mode = self.profile.mode()
        self.python = Path(sys.prefix)/'Scripts/python.exe'
        self.script = app_root()/'src/voice_studio/speaker_enroll_entry.py'
        self.stage = None
        self.pending_key = None
        self.slot = 'standard'
        self.phase, self.message = 'idle', ''
        self.progress = self.level = 0
        self.child = QProcess(self)
        self.child.setStandardErrorFile(QProcess.nullDevice())
        self.child.readyReadStandardOutput.connect(self._read)
        self.child.finished.connect(self._finished)
        self.child.errorOccurred.connect(self._process_error)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._timeout)
        self.closing = False
        self._active = False
        self._registered = False
        self._invalid = ''
        self._refresh()

    @property
    def busy(self):
        return self.stage is not None or self.pending_key is not None

    def _timeout(self):
        self._abort('等待麦克风释放超时，未开始录入。请在设备停止后重试。'
                    if self.pending_key is not None else '录入超时，已取消。请检查设备后重试。')

    def _refresh(self):
        self._invalid = ''
        self.readings = ()
        try:
            self.readings = self.profile.slots()
            self._registered = bool(self.readings)
            self._active = self.profile.enabled()
        except (ValueError, OSError):
            self._active = False
            self._registered = True
            self._invalid = '声纹文件无法读取。请重新录入或删除声纹。'

    def microphone(self):
        w = self.window
        device = w.selected_audio_device(w.mic, 'input')
        return device if is_physical_microphone(device) and device.get('key') else None

    def _supported(self):
        return (os.name == 'nt' and not getattr(sys, 'frozen', False)
                and not self.window.cloud and not self.window.local)

    def _transitioning(self):
        w = self.window
        return bool(self.closing or w.loading or w.stopping or w.probing or w.route_checking
                    or w.resource_dialog is not None or w.device_scenes.state['busy'])

    def _locked(self):
        return self._transitioning() or self.window.running or self.window.natural_mode.active

    def _ready(self):
        if not self._supported():
            return '只听我说需要 Windows 本地源码版。'
        if not self.python.is_file() or not self.script.is_file() or not speaker_assets.available():
            return speaker_assets.SETUP_HINT
        return ''

    def requested(self):
        if self.busy:
            raise ValueError('请等待录入完成或先取消录入。')
        was_enabled = self._active
        self._refresh()
        if self._invalid:
            raise ValueError(self._invalid)
        if was_enabled and not self._active:
            self._invalid = '声纹状态已变化，请重新录入或确认关闭。'
            self._active = True
            self._registered = True
            raise ValueError(self._invalid)
        if self._active:
            problem = self._ready()
            if problem:
                raise ValueError(problem)
        return self._active

    def snapshot(self):
        device = self.microphone()
        locked = self._locked()
        problem = self._ready()
        reason = (problem or ('请在设置中选择已确认的 WASAPI 实体麦克风。' if not device else '')
                  or ('正在切换音频设备，请稍等。' if self._transitioning() else ''))
        activity = None
        if self._active and self.window.running and not self.window.stopping:
            health = getattr(self.window, 'last_audio_health', {}).get('speaker_focus')
            if (isinstance(health, dict) and health.get('enabled') is True
                    and health.get('activity') in ('passed', 'muted', 'reduced', 'quiet')):
                activity = health['activity']
        return dict(visible=self._supported() or self._registered,
                    registered=self._registered, enabled=self._active, invalid=bool(self._invalid),
                    readings=list(self.readings), slot=self.slot,
                    activity=activity, mode=self.mode,
                    can_change_mode=self._active and not self._transitioning() and not self.busy,
                    available=not problem, locked=locked, busy=self.busy,
                    can_enroll=not reason and not self.busy and not locked,
                    can_stop_enroll=not reason and not self.busy and self.window.running,
                    device=(device or {}).get('name', ''),
                    phase=self.phase, progress=self.progress, level=self.level, reason=reason,
                    message=self.message or self._invalid)

    def sync_controls(self):
        w = self.window
        if w.noise_rack_panel is not None:
            w.noise_rack_panel.setEnabled(not (w.natural_mode.selected or self._active or self.busy))
        if self._active:
            w.input_noise.setEnabled(False)
            w.denoise_strength.setEnabled(False)
            w.denoise_hint.setText('只听我说已接管输入降噪。关闭后恢复你的降噪设置。')
        if self.busy:
            for control in (w.start_button, w.global_start_button, w.record_button,
                            w.refresh_button, w.mic, w.monitor, w.hostapi):
                control.setEnabled(False)
            w.action_note.setText('正在停止变声，等待麦克风释放。' if self.pending_key is not None
                                  else '正在录入声纹，完成后即可变声或开启耳返。')

    def dispatch(self, op):
        if op == 'cancel':
            if self.busy:
                self._abort('')
            return
        if op in FILTER_MODES:
            if not self.snapshot()['can_change_mode']:
                raise ValueError('请先开启“只听我说”并等待设备就绪。')
            if op == self.mode:
                return
            w = self.window
            self.profile.set_mode(op)
            try:
                if w.running:
                    sent = (w.natural_mode.bridge.set_speaker_mode(op) if w.natural_mode.active else
                            w.bridge.send(dict(command='speaker_mode', mode=op)))
                    if not sent:
                        raise ValueError('无法切换过滤方式，请确认引擎正在运行。')
            except Exception:
                self.profile.set_mode(self.mode)
                raise
            self.mode = op
            w.update_actions()
            return
        slot = 'dialect' if op in ('stop_enroll_dialect', 'enroll_dialect', 'delete_dialect') else 'standard'
        if op in ('stop_enroll','stop_enroll_dialect'):
            state = self.snapshot()
            if not state['can_stop_enroll']:
                raise ValueError(state['reason'] or '变声状态已变化，请重试。')
            device = self.microphone()
            if not device:
                raise ValueError('麦克风已断开，请确认设备后重试。')
            self.slot = slot
            self.pending_key = device['key']
            self.phase, self.message = 'releasing', ''
            self.progress = self.level = 0
            self.timer.start(15000)
            try:
                self.window.stop(for_enrollment=True)
            except Exception:
                self._abort('未能停止变声，本次未录入。')
                raise
            return
        if op not in ('enroll','enroll_dialect','enable','disable','delete','delete_dialect'):
            raise ValueError('声纹操作无效。')
        if self._locked() or self.busy:
            raise ValueError('请先结束当前操作，再调整只听我说。')
        if op in ('enroll', 'enroll_dialect', 'enable'):
            problem = self._ready()
            if problem:
                raise ValueError(problem)
        if op in ('enroll', 'enroll_dialect'):
            device = self.microphone()
            if not device:
                raise ValueError('请先选择已确认的 WASAPI 实体麦克风。')
            self.slot = slot
            self._begin(device['key'])
            return
        if op in ('delete', 'delete_dialect'):
            if self._invalid and op == 'delete':
                self.profile.delete()
            else:
                self.profile.remove_sample(slot)
            self.message = ('已删除这份声纹，另一份仍保留。' if self.profile.present()
                            else '已删除本机声纹，已关闭只听我说。')
        else:
            self.profile.enable(op == 'enable')
            self.message = '已开启，变声与耳返都会过滤旁人声音。' if op == 'enable' else '已关闭，声纹仍保存在本机。'
        self.phase = 'idle'
        self._refresh()
        self.window.update_actions()

    def on_idle(self, data):
        # Only a deliberate stop-and-enroll can arm the microphone. Late
        # idle events after a cancel, timeout or window close are harmless.
        key = self.pending_key
        if key is None:
            return
        if data.get('cleanup_ok', data.get('cleanup_complete')) is not True:
            self._abort('未确认麦克风已释放，本次未录入。请重试。')
            return
        device = self.microphone()
        if self._locked() or not device or device['key'] != key:
            self._abort('麦克风或设备状态已变化，请确认后重试。')
            return
        if problem := self._ready():
            self._abort(problem)
            return
        self.timer.stop()
        self.pending_key = None
        try:
            self._begin(key)
        except OSError:
            self.phase, self.message = 'error', '无法准备声纹目录，请检查本地存储后重试。'
            self.window.update_actions()

    def _begin(self, key):
        self.window.stop_preview()
        self.profile.path.parent.mkdir(parents=True, exist_ok=True)
        self.stage = tempfile.TemporaryDirectory(dir=self.profile.path.parent, prefix='.enroll-')
        self.phase, self.message = 'preparing', ''
        self.progress = self.level = 0
        self._buffer = b''
        self._completed = self._cancelled = False
        self._error = ''
        self.child.setWorkingDirectory(str(app_root()))
        self.child.setProgram(str(self.python))
        self.child.setArguments(['-I','-B','-u',str(self.script),'--input-key',key,
                                 '--directory', self.stage.name])
        self.window.update_actions()
        self.timer.start(45000)
        self.child.start()

    def _read(self):
        data = bytes(self.child.readAllStandardOutput())
        if self.stage is None or self._cancelled:
            return
        self._buffer += data
        if len(self._buffer) > 32768:
            self._abort('声纹进程响应异常，本次未保存。')
            return
        while b'\n' in self._buffer:
            line, self._buffer = self._buffer.split(b'\n', 1)
            try:
                packet = json.loads(line.decode('utf-8'))
                if not isinstance(packet, dict) or self._completed:
                    raise ValueError
                if packet.get('event') == 'progress':
                    phase = packet['phase']
                    if phase not in ('preparing','capturing','checking'):
                        raise ValueError
                    if any(type(packet[k]) is not int or not 0 <= packet[k] <= 100
                           for k in ('progress','level')):
                        raise ValueError
                    self.phase = phase
                    self.progress, self.level = packet['progress'], packet['level']
                elif packet.get('event') == 'completed':
                    self._completed = True
                elif packet.get('event') == 'error':
                    self._error = str(packet.get('message',''))[:240] or '录入失败，请重试。'
                else:
                    raise ValueError
            except (TypeError, KeyError, ValueError):
                self._abort('声纹进程响应异常，本次未保存。')
                return

    def _process_error(self, error):
        if error == QProcess.FailedToStart and self.stage is not None:
            self._error = '无法启动声纹进程，请检查本地环境。'
            self._finished(-1, QProcess.CrashExit)

    def _abort(self, error):
        if not self.busy:
            return
        if self.pending_key is not None:
            self.timer.stop()
            self.pending_key = None
            self.phase = 'error' if error else 'cancelled'
            self.message = error or '已取消，本次未录入。'
            if not self.closing:
                self.window.update_actions()
            return
        self._cancelled = True
        self._error = error
        self.phase, self.level = 'cancelling', 0
        self.timer.stop()
        if self.child.state() != QProcess.NotRunning:
            self.child.kill()

    def _finished(self, code, status):
        if self.stage is None:
            return
        self.timer.stop()
        self._read()
        self.level = 0
        try:
            if self._cancelled and not self._error:
                self.phase, self.message = 'cancelled', '已取消，本次未保存。'
            elif (self._error or code != 0 or status != QProcess.NormalExit or not self._completed
                    or self._buffer.strip()):
                self.phase, self.message = 'error', self._error or '声纹录入中断，本次未保存。'
            else:
                from .speaker_focus import deserialize
                staged = SpeakerProfile(Path(self.stage.name))
                sample = staged.read_active()
                deserialize(sample)
                if self._invalid and self.slot == 'standard':
                    os.replace(staged.path, self.profile.path)
                else:
                    self.profile.replace_sample(self.slot, sample)
                label = '方言' if self.slot == 'dialect' else '普通话'
                self.phase, self.message = 'success', f'{label}声纹已在本机加密保存，已开启只听我说。'
        except (OSError, ValueError):
            self.phase, self.message = 'error', '声纹校验或保存失败，已保留原设置。'
        finally:
            stage, self.stage = self.stage, None
            try:
                stage.cleanup()
            except OSError:
                self.message += ' 临时加密文件未能清理，请检查本地数据目录。'
            self._refresh()
            if not self.closing:
                self.window.update_actions()

    def close(self):
        if self.busy:
            self.closing = True
            self._abort('')
            self.child.waitForFinished(3000)
            if self.busy and self.child.state() == QProcess.NotRunning:
                self._finished(-1, QProcess.CrashExit)
        return not self.busy
