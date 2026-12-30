"""Audition clips on an explicit output, independent of the VC route."""
from pathlib import Path
import sys
from PySide6.QtCore import QObject, QTimer, QUrl, Signal


def endpoint_identity(value):
    if isinstance(value, str):
        return value.rstrip('\x00').casefold()
    raw = bytes(value)
    encoding = 'utf-16-le' if b'\x00' in raw[:-1] else 'utf-8'
    return raw.decode(encoding, errors='strict').rstrip('\x00').casefold()


def virtual_preview_output(description):
    # Exclusion only, never used to authorize a VC/driver route. Public
    # audition audio must not silently enter a known game/OBS virtual input.
    text = description.casefold()
    return any(word in text for word in ('cable', 'voicemeeter', 'vb-audio',
        'voxmod', '声域', 'virtual', 'blackhole', 'loopback', 'dubbing'))


def available_outputs():
    from PySide6.QtMultimedia import QMediaDevices
    return [device for device in QMediaDevices.audioOutputs()
            if not virtual_preview_output(device.description())]


class AudioPreview(QObject):
    started = Signal(str)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.active = False
        if sys.platform == 'darwin':
            # Preserve the existing Mac package's native player and dependency
            # set. Windows routed audition uses Qt Multimedia below.
            from PySide6.QtCore import QProcess
            self.process = QProcess(self)
            self.process.finished.connect(self._native_finished)
            return
        from PySide6.QtMultimedia import QAudioOutput, QMediaDevices
        self.devices = QMediaDevices(self)
        self.devices.audioOutputsChanged.connect(self._devices_changed)
        self.selected_identity = None
        self.output = QAudioOutput(self)
        self.output.setVolume(.8)
        self.player = None
        self._replace_player()
        self.watchdog = QTimer(self)
        self.watchdog.setSingleShot(True)
        self.watchdog.setInterval(10000)
        self.watchdog.timeout.connect(lambda: self._error(None, '试听启动超时，请重新选择耳机后重试'))

    def _replace_player(self):
        from PySide6.QtMultimedia import QMediaPlayer
        previous = self.player
        if previous is not None:
            previous.blockSignals(True)
            previous.setAudioOutput(None)
            previous.deleteLater()
        current = QMediaPlayer(self)
        self.player = current
        current.setAudioOutput(self.output)
        current.errorOccurred.connect(lambda code, message:
            self._error(code, message) if self.player is current else None)
        current.mediaStatusChanged.connect(lambda status:
            self._status(status) if self.player is current else None)
        current.playbackStateChanged.connect(lambda state:
            self._state(state) if self.player is current else None)

    def play(self, path, output_id=None):
        path = Path(path).resolve(strict=True)
        if sys.platform == 'darwin':
            self.stop()
            self.process.setProgram('/usr/bin/afplay')
            self.process.setArguments([str(path)])
            self.process.start()
            if not self.process.waitForStarted(1000):
                raise RuntimeError('无法启动 macOS 试听播放器')
            self.active = True
            self.started.emit('Mac 默认播放设备')
            return
        self.stop()
        if not output_id:
            raise RuntimeError('请在音色库选择试听耳机或音箱；试听不使用 CABLE 线路')
        matches = [device for device in available_outputs()
                   if endpoint_identity(device.id()) == endpoint_identity(output_id)]
        if len(matches) != 1:
            raise RuntimeError('试听设备已断开或无法唯一确认，请刷新并重新选择耳机')
        self._replace_player()
        self.output.setDevice(matches[0])
        self.selected_identity = endpoint_identity(matches[0].id())
        self.output.setMuted(False)
        self.active = True
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.watchdog.start()
        self.player.play()

    def _error(self, code, message):
        if not self.active:
            return
        self.stop()
        self.failed.emit(str(message or '音频播放失败，请检查所选试听设备'))

    def _devices_changed(self):
        if self.active and not any(endpoint_identity(d.id()) == self.selected_identity for d in available_outputs()):
            self._error(None, '试听设备已断开；已停止播放，没有切换到默认 CABLE 线路')

    def _status(self, status):
        from PySide6.QtMultimedia import QMediaPlayer
        if self.active and status == QMediaPlayer.EndOfMedia:
            self.stop()
            self.finished.emit()

    def _state(self, state):
        from PySide6.QtMultimedia import QMediaPlayer
        if self.active and state == QMediaPlayer.PlayingState:
            self.watchdog.stop()
            self.started.emit(self.output.device().description())

    def stop(self):
        self.active = False
        if sys.platform == 'darwin':
            from PySide6.QtCore import QProcess
            if self.process.state() != QProcess.NotRunning:
                self.process.kill()
                self.process.waitForFinished(1000)
            return
        self.watchdog.stop()
        self.player.stop()

    def _native_finished(self, code, status):
        if self.active:
            self.active = False
            if code:
                self.failed.emit('macOS 试听播放失败')
            else:
                self.finished.emit()
